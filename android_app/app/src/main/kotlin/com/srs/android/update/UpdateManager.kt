package com.srs.android.update

import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInfo
import android.content.pm.PackageInstaller
import android.content.pm.PackageManager
import android.os.Build
import com.srs.android.BuildConfig
import com.srs.android.data.DebugLog
import com.srs.android.data.GitHubRelease
import com.srs.android.data.SettingsStore
import com.srs.android.data.UpdateCache
import com.srs.android.data.UpdateCheckState
import com.srs.android.data.UpdatePolicy
import com.srs.android.data.UpdatePolicy.SelectedRelease
import com.srs.android.data.UpdatePolicy.VerifyFailure
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.serialization.decodeFromString
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import okhttp3.Call
import okhttp3.Callback
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.security.MessageDigest
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import java.util.concurrent.TimeUnit
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

/**
 * In-app updater backed by GitHub Releases.
 *
 * Uses its own plain OkHttpClient (system trust, not the pinned host client)
 * and validates every URL and redirect against [UpdatePolicy]'s allowlist.
 * The running app keeps versionName "1.0", so installability is decided only
 * from the downloaded APK's versionCode and signing certificate, never from
 * the tag or file name.
 */
class UpdateManager(
    private val context: Context,
    private val settings: SettingsStore,
    private val debugLog: DebugLog?,
) {
    sealed interface CheckOutcome {
        data class UpToDate(
            val tag: String,
            val checkedAtMs: Long,
            val htmlUrl: String? = null,
            val repo: String = UpdatePolicy.DEFAULT_REPO,
        ) : CheckOutcome
        data class Available(
            val selected: SelectedRelease,
            val checkedAtMs: Long,
            val repo: String = UpdatePolicy.DEFAULT_REPO,
            val token: String = "",
        ) : CheckOutcome
        data class Error(val message: String, val retryAfterMs: Long? = null) : CheckOutcome
    }

    sealed interface InstallOutcome {
        data object NeedPermission : InstallOutcome
        data class UpToDate(val tag: String) : InstallOutcome
        data object Installing : InstallOutcome
        data class Error(
            val message: String,
            val failure: VerifyFailure? = null,
        ) : InstallOutcome
    }

    /** One-shot install callback event; replay 0, so new ViewModels never see old events. */
    data class InstallEvent(
        val sessionId: Int,
        val success: Boolean,
        val message: String? = null,
    )

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
    }

    private val userAgent =
        "VoxNote-Android/${BuildConfig.VERSION_NAME} (com.srs.android; vc${BuildConfig.VERSION_CODE})"

    private val baseClient: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .callTimeout(60, TimeUnit.SECONDS)
        .followRedirects(false)
        .followSslRedirects(false)
        .build()

    // Downloads can be several megabytes over a slow link; redirects are still
    // followed manually and validated hop by hop.
    private val downloadClient: OkHttpClient = baseClient.newBuilder()
        .readTimeout(60, TimeUnit.SECONDS)
        .callTimeout(600, TimeUnit.SECONDS)
        .build()

    private val checkMutex = Mutex()
    private val downloadMutex = Mutex()

    private val _installEvents = MutableSharedFlow<InstallEvent>(extraBufferCapacity = 4)
    val installEvents: SharedFlow<InstallEvent> = _installEvents.asSharedFlow()

    // AOSP bug: GET_SIGNING_CERTIFICATES alone yields signingInfo == null for
    // archives (and some installed queries); OR in GET_SIGNATURES and fall
    // back to PackageInfo.signatures when signingInfo still comes back null.
    @Suppress("DEPRECATION")
    private val signerQueryFlags: Int =
        PackageManager.GET_SIGNING_CERTIFICATES or PackageManager.GET_SIGNATURES

    @Volatile
    private var cleanupDone = false

    @Volatile
    private var installedShaCache: String? = null

    private val updatesDir: File get() = File(context.cacheDir, "updates")
    private val cacheFile: File get() = File(context.cacheDir, CACHE_FILE_NAME)

    // --- Cache housekeeping ------------------------------------------------

    /** Delete leftover partial downloads (older than 5 min) and stale cached APKs (older than 1 day). */
    suspend fun cleanupCache() {
        downloadMutex.withLock { cleanupCacheLocked() }
    }

    private fun cleanupCacheLocked() {
        cleanupDone = true
        runCatching {
            val dir = updatesDir
            if (!dir.isDirectory) return@runCatching
            val now = System.currentTimeMillis()
            val partCutoff = now - STALE_PART_MS
            val apkCutoff = now - STALE_APK_MS
            val files = dir.listFiles() ?: return@runCatching
            for (file in files) {
                if (!file.isFile) continue
                when {
                    file.name.endsWith(".part") && file.lastModified() < partCutoff ->
                        runCatching { file.delete() }
                    file.name == APK_FILE_NAME && file.lastModified() < apkCutoff ->
                        runCatching { file.delete() }
                }
            }
        }
    }

    private suspend fun ensureCleanup() {
        if (!cleanupDone) cleanupCache()
    }

    private fun ensureCleanupLocked() {
        if (!cleanupDone) cleanupCacheLocked()
    }

    private fun deleteCachedApk() {
        runCatching { File(updatesDir, APK_FILE_NAME).delete() }
    }

    /** Drop the cached releases response after the update source changes. */
    fun clearCache() {
        runCatching { cacheFile.delete() }
    }

    // --- Update check ------------------------------------------------------

    suspend fun checkLatest(): CheckOutcome = checkMutex.withLock {
        withContext(Dispatchers.IO) {
            try {
                ensureCleanup()
                val startedAt = System.currentTimeMillis()
                val repo = UpdatePolicy.effectiveRepo(
                    runCatching { settings.loadUpdateRepo() }.getOrDefault("")
                )
                val token = runCatching { settings.loadUpdateToken() }.getOrDefault("")
                val authorized = token.isNotEmpty()
                val cached = readCache()?.takeIf {
                    it.repo == repo && it.authorized == authorized
                }
                val cache = cached?.takeIf { !it.etag.isNullOrBlank() }
                val url = UpdatePolicy.releasesUrl(repo)
                var result = try {
                    apiGet(url, cache?.etag, token)
                } catch (e: CancellationException) {
                    throw e
                } catch (e: IOException) {
                    // No HTTP response: do not burn the daily window, just
                    // back off briefly so an offline launch retries soon.
                    persistNetworkBackoff(startedAt)
                    debugLog?.log(DebugLog.Tag.APP, "update check failed", e.message)
                    return@withContext CheckOutcome.Error(e.message ?: "Network error")
                } catch (e: Exception) {
                    persistCheck(startedAt, null)
                    debugLog?.logError("update check failed", e)
                    return@withContext CheckOutcome.Error(e.message ?: "Update check failed")
                }
                if (result.code == 304 && cache?.body?.isNotBlank() != true) {
                    // 304 without a matching cached body: refetch unconditionally.
                    result = try {
                        apiGet(url, null, token)
                    } catch (e: CancellationException) {
                        throw e
                    } catch (e: IOException) {
                        persistNetworkBackoff(startedAt)
                        debugLog?.log(DebugLog.Tag.APP, "update check failed", e.message)
                        return@withContext CheckOutcome.Error(e.message ?: "Network error")
                    } catch (e: Exception) {
                        persistCheck(startedAt, null)
                        debugLog?.logError("update check failed", e)
                        return@withContext CheckOutcome.Error(e.message ?: "Update check failed")
                    }
                }
                val now = System.currentTimeMillis()
                val body: String = when (result.code) {
                    200 -> result.body
                    304 -> cache?.body?.takeIf { it.isNotBlank() } ?: run {
                        persistCheck(now, null)
                        return@withContext CheckOutcome.Error("Update check failed: empty cache")
                    }
                    401 -> {
                        persistCheck(now, null)
                        return@withContext CheckOutcome.Error(
                            "GitHub token was rejected. Check the token in Settings > Updates."
                        )
                    }
                    403, 429 -> {
                        val rateLimited = result.code == 429 ||
                            result.rateLimitRemaining?.trim() == "0" ||
                            !result.retryAfter.isNullOrBlank()
                        if (!rateLimited) {
                            persistCheck(now, null)
                            return@withContext CheckOutcome.Error(
                                "GitHub returned HTTP 403: ${httpErrorDetail(result.body)}"
                            )
                        }
                        val retryAfterMs =
                            computeRetryAfterMs(result.retryAfter, result.rateLimitReset, now)
                        persistCheck(now, retryAfterMs?.let { now + it })
                        debugLog?.log(
                            DebugLog.Tag.APP,
                            "update check rate limited",
                            "retryAfterMs=$retryAfterMs",
                        )
                        val message = if (!authorized) {
                            "GitHub rate limit reached. Try again later, or add a GitHub token " +
                                "in Settings > Updates."
                        } else {
                            "GitHub rate limit reached. Try again later."
                        }
                        return@withContext CheckOutcome.Error(message, retryAfterMs)
                    }
                    404 -> {
                        persistCheck(now, null)
                        return@withContext CheckOutcome.Error(
                            "Repository $repo not found, or it is private and needs a token."
                        )
                    }
                    else -> {
                        persistCheck(now, null)
                        return@withContext CheckOutcome.Error("HTTP ${result.code}")
                    }
                }
                val releases = try {
                    json.decodeFromString<List<GitHubRelease>>(body)
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    persistCheck(now, null)
                    return@withContext CheckOutcome.Error("Could not read GitHub releases")
                }
                if (result.code == 200) {
                    runCatching {
                        cacheFile.parentFile?.mkdirs()
                        cacheFile.writeText(
                            json.encodeToString(UpdateCache(result.etag, body, repo, authorized))
                        )
                    }
                }
                val selected = UpdatePolicy.selectRelease(releases) ?: run {
                    persistCheck(now, null)
                    return@withContext CheckOutcome.Error(
                        "No Android update found in GitHub Releases"
                    )
                }
                val installedVersionCode = BuildConfig.VERSION_CODE.toLong()
                val installedSha = installedApkSha256()
                val installedSigners = installedSignerSha256s()
                val state = runCatching { settings.loadUpdateCheckState() }.getOrNull()
                    ?: UpdateCheckState(0L, 0L, "", 0L)
                val availability = UpdatePolicy.decideAvailability(
                    installedSha256 = installedSha,
                    lastSeenFingerprint = state.lastSeenFingerprint,
                    lastSeenVersionCode = state.lastSeenVersionCode,
                    installedVersionCode = installedVersionCode,
                    selected = selected,
                    repo = repo,
                )
                persistCheck(now, null)
                debugLog?.log(
                    DebugLog.Tag.APP,
                    "update check",
                    "repo=$repo tag=${selected.tag} available=" +
                        "${availability == UpdatePolicy.Availability.AVAILABLE} " +
                        "signers=${installedSigners.size}",
                )
                when (availability) {
                    UpdatePolicy.Availability.UP_TO_DATE ->
                        CheckOutcome.UpToDate(
                            selected.tag,
                            now,
                            selected.release.html_url.takeIf { it.isNotBlank() },
                            repo,
                        )
                    UpdatePolicy.Availability.AVAILABLE ->
                        CheckOutcome.Available(selected, now, repo, token)
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                val now = System.currentTimeMillis()
                persistCheck(now, null)
                debugLog?.logError("update check failed", e)
                CheckOutcome.Error(e.message ?: "Update check failed")
            }
        }
    }

    private suspend fun persistCheck(nowMs: Long, nextAllowedAtMs: Long?) {
        runCatching { settings.markUpdateChecked(nowMs, nextAllowedAtMs) }
    }

    private suspend fun persistNetworkBackoff(nowMs: Long) {
        runCatching { settings.setUpdateNextAllowedAt(nowMs + NETWORK_BACKOFF_MS) }
    }

    private fun readCache(): UpdateCache? = runCatching {
        if (!cacheFile.exists()) return@runCatching null
        json.decodeFromString<UpdateCache>(cacheFile.readText())
    }.getOrNull()

    private fun computeRetryAfterMs(
        retryAfter: String?,
        rateLimitReset: String?,
        nowMs: Long,
    ): Long? {
        var delay: Long? = null
        val raw = retryAfter?.trim()
        if (!raw.isNullOrEmpty()) {
            delay = raw.toLongOrNull()?.let { seconds ->
                try {
                    Math.multiplyExact(seconds.coerceAtLeast(0L), 1000L)
                } catch (_: ArithmeticException) {
                    Long.MAX_VALUE
                }
            } ?: run {
                try {
                    val at = ZonedDateTime.parse(raw, DateTimeFormatter.RFC_1123_DATE_TIME)
                        .toInstant().toEpochMilli()
                    (at - nowMs).coerceAtLeast(0L)
                } catch (_: Exception) {
                    null
                }
            }
        }
        if (delay == null) {
            val reset = rateLimitReset?.trim()?.toLongOrNull()
            if (reset != null) {
                val resetMs = try {
                    Math.multiplyExact(reset, 1000L)
                } catch (_: ArithmeticException) {
                    null
                }
                if (resetMs != null && resetMs > nowMs) delay = resetMs - nowMs
            }
        }
        return delay?.coerceIn(0L, MAX_RATE_LIMIT_BACKOFF_MS)
    }

    private fun httpErrorDetail(body: String): String {
        val compact = body.trim().replace(Regex("\\s+"), " ")
        return compact.take(200).ifEmpty { "Forbidden" }
    }

    // --- Installed app info ------------------------------------------------

    private fun installedApkSha256(): String? {
        installedShaCache?.let { return it }
        val sha = runCatching {
            val path: String? = context.applicationInfo.sourceDir
            if (path.isNullOrBlank()) return@runCatching null
            val md = MessageDigest.getInstance("SHA-256")
            FileInputStream(path).use { input ->
                val buffer = ByteArray(64 * 1024)
                while (true) {
                    val n = input.read(buffer)
                    if (n < 0) break
                    if (n > 0) md.update(buffer, 0, n)
                }
            }
            digestToHex(md.digest())
        }.getOrNull()
        if (sha != null) installedShaCache = sha
        return sha
    }

    @Suppress("DEPRECATION")
    private fun signerHashes(info: PackageInfo): Set<String> {
        val signers = info.signingInfo?.apkContentsSigners ?: info.signatures
        if (signers == null || signers.isEmpty()) return emptySet()
        return UpdatePolicy.signerSha256Set(signers.map { it.toByteArray() })
    }

    private fun installedSignerSha256s(): Set<String> = runCatching {
        val pm = context.packageManager
        val info = if (Build.VERSION.SDK_INT >= 33) {
            pm.getPackageInfo(
                context.packageName,
                PackageManager.PackageInfoFlags.of(signerQueryFlags.toLong()),
            )
        } else {
            @Suppress("DEPRECATION")
            pm.getPackageInfo(context.packageName, signerQueryFlags)
        }
        signerHashes(info)
    }.getOrDefault(emptySet())

    // --- Download + install ------------------------------------------------

    suspend fun downloadAndInstall(
        selected: SelectedRelease,
        repo: String,
        token: String,
        onProgress: (Long, Long) -> Unit,
    ): InstallOutcome = downloadMutex.withLock {
        withContext(Dispatchers.IO) {
            val asset = selected.asset
            val fingerprint = UpdatePolicy.assetFingerprint(selected, repo)
            val downloadUrl = UpdatePolicy.downloadUrlFor(asset, token.isNotEmpty())
            val dir = updatesDir
            val part = File(dir, PART_FILE_NAME)
            val apk = File(dir, APK_FILE_NAME)
            try {
                ensureCleanupLocked()
                if (!context.packageManager.canRequestPackageInstalls()) {
                    return@withContext InstallOutcome.NeedPermission
                }
                if (downloadUrl == null) {
                    return@withContext InstallOutcome.Error(
                        "The update download URL is not allowed."
                    )
                }
                val expectedSize = if (asset.size > 0) asset.size else DEFAULT_EXPECTED_BYTES
                val usable = runCatching { context.cacheDir.usableSpace }.getOrDefault(0L)
                if (usable <= expectedSize * 2 + FREE_SPACE_MARGIN_BYTES) {
                    return@withContext InstallOutcome.Error(
                        "Not enough free storage to download the update."
                    )
                }
                dir.mkdirs()
                runCatching { part.delete() }
                val md = MessageDigest.getInstance("SHA-256")
                try {
                    downloadToFile(
                        url = downloadUrl,
                        part = part,
                        onProgress = onProgress,
                        expectedSize = asset.size,
                        digest = md,
                        token = token,
                    )
                } catch (e: CancellationException) {
                    runCatching { part.delete() }
                    throw e
                } catch (e: UpdateFailure) {
                    runCatching { part.delete() }
                    return@withContext InstallOutcome.Error(
                        e.message ?: "Update download failed.",
                        e.failure,
                    )
                } catch (e: Exception) {
                    runCatching { part.delete() }
                    return@withContext InstallOutcome.Error(
                        e.message ?: "Update download failed."
                    )
                }
                val fileSha = digestToHex(md.digest())
                val expectedSha = UpdatePolicy.digestHex(asset.digest)
                if (expectedSha != null && !expectedSha.equals(fileSha, ignoreCase = true)) {
                    runCatching { part.delete() }
                    return@withContext InstallOutcome.Error(
                        "The downloaded APK failed the SHA-256 check.",
                        VerifyFailure.DIGEST_MISMATCH,
                    )
                }
                runCatching { if (apk.exists()) apk.delete() }
                if (!part.renameTo(apk)) {
                    runCatching { part.delete() }
                    return@withContext InstallOutcome.Error(
                        "Could not save the downloaded update."
                    )
                }

                val archive = inspectArchive(apk)
                if (archive == null) {
                    runCatching { apk.delete() }
                    return@withContext InstallOutcome.Error(
                        "The downloaded file is not a valid APK.",
                        VerifyFailure.INVALID_APK,
                    )
                }
                val failure = UpdatePolicy.verifyDownloadedApk(
                    expectedPackage = context.packageName,
                    actualPackage = archive.packageName,
                    remoteVersionCode = archive.versionCode,
                    installedVersionCode = BuildConfig.VERSION_CODE.toLong(),
                    installedSignerSha256s = installedSignerSha256s(),
                    archiveSignerSha256s = archive.signers,
                    fileSha256 = fileSha,
                    expectedFileSha256 = expectedSha,
                )
                if (failure != null) {
                    runCatching { apk.delete() }
                    if (failure == VerifyFailure.VERSION_NOT_NEWER) {
                        runCatching {
                            settings.setUpdateSeen(
                                fingerprint,
                                archive.versionCode,
                            )
                        }
                        return@withContext InstallOutcome.UpToDate(selected.tag)
                    }
                    return@withContext InstallOutcome.Error(failureMessage(failure), failure)
                }
                // Persist before handing off to PackageInstaller so a later
                // failed install still suppresses re-downloading this asset.
                runCatching {
                    settings.setUpdateSeen(fingerprint, archive.versionCode)
                }

                return@withContext try {
                    installApk(apk)
                    InstallOutcome.Installing
                } catch (e: CancellationException) {
                    runCatching { apk.delete() }
                    throw e
                } catch (e: Exception) {
                    runCatching { apk.delete() }
                    debugLog?.logError("update install failed", e)
                    InstallOutcome.Error(e.message ?: "Could not start the installer.")
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                runCatching { part.delete() }
                debugLog?.logError("update failed", e)
                InstallOutcome.Error(e.message ?: "Update failed.")
            }
        }
    }

    private class UpdateFailure(
        message: String,
        val failure: VerifyFailure? = null,
    ) : Exception(message)

    private suspend fun downloadToFile(
        url: String,
        part: File,
        onProgress: (Long, Long) -> Unit,
        expectedSize: Long,
        digest: MessageDigest,
        token: String,
    ) {
        var current = url
        var hops = 0
        while (true) {
            if (!UpdatePolicy.isAllowedUpdateUrl(current)) {
                throw UpdateFailure("The update download URL is not allowed.")
            }
            val builder = Request.Builder()
                .url(current)
                .header("User-Agent", userAgent)
            // API asset downloads need the octet-stream Accept and (for
            // private repos) the token; never forward the token to any other
            // host on the redirect chain.
            if (UpdatePolicy.isApiGitHubUrl(current)) {
                builder.header("Accept", "application/octet-stream")
                if (token.isNotEmpty()) builder.header("Authorization", "Bearer $token")
            }
            val request = builder.get().build()
            val response = execute(downloadClient, request)
            if (response.code in REDIRECT_CODES) {
                val location = response.header("Location")
                val resolved = if (location.isNullOrBlank()) null
                else response.request.url.resolve(location)
                response.close()
                if (resolved == null) throw IOException("Download redirect had no location")
                val next = resolved.toString()
                if (!UpdatePolicy.isAllowedUpdateUrl(next)) {
                    throw UpdateFailure("The update download redirect is not allowed.")
                }
                if (hops >= MAX_REDIRECTS) throw IOException("Too many redirects")
                hops++
                current = next
                continue
            }
            if (response.code !in 200..299) {
                val code = response.code
                response.close()
                throw IOException("HTTP $code")
            }
            response.use { resp ->
                val body = resp.body ?: throw IOException("Empty download response")
                val total = if (expectedSize > 0) expectedSize else -1L
                FileOutputStream(part).use { out ->
                    body.byteStream().use { input ->
                        val buffer = ByteArray(64 * 1024)
                        var bytesRead = 0L
                        onProgress(0L, total)
                        while (true) {
                            currentCoroutineContext().ensureActive()
                            val n = input.read(buffer)
                            if (n < 0) break
                            if (n == 0) continue
                            bytesRead += n
                            if (bytesRead > UpdatePolicy.MAX_APK_BYTES) {
                                throw UpdateFailure(
                                    "The update file is larger than the allowed limit."
                                )
                            }
                            out.write(buffer, 0, n)
                            digest.update(buffer, 0, n)
                            onProgress(bytesRead, total)
                        }
                        out.flush()
                        if (expectedSize > 0 && bytesRead != expectedSize) {
                            throw UpdateFailure("The update download was incomplete.")
                        }
                    }
                }
            }
            return
        }
    }

    private data class ArchiveInfo(
        val packageName: String,
        val versionCode: Long,
        val signers: Set<String>?,
    )

    private fun inspectArchive(apk: File): ArchiveInfo? = runCatching {
        val pm = context.packageManager
        val path = apk.absolutePath
        val info = if (Build.VERSION.SDK_INT >= 33) {
            pm.getPackageArchiveInfo(
                path,
                PackageManager.PackageInfoFlags.of(signerQueryFlags.toLong()),
            )
        } else {
            @Suppress("DEPRECATION")
            pm.getPackageArchiveInfo(path, signerQueryFlags)
        } ?: return@runCatching null
        val pkg = info.packageName ?: return@runCatching null
        val signers = signerHashes(info)
        ArchiveInfo(pkg, info.longVersionCode, signers)
    }.getOrNull()

    private fun installApk(apk: File) {
        val installer = context.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(
            PackageInstaller.SessionParams.MODE_FULL_INSTALL
        ).apply {
            setSize(apk.length())
        }
        val sessionId = installer.createSession(params)
        try {
            val session = installer.openSession(sessionId)
            try {
                FileInputStream(apk).use { input ->
                    session.openWrite("base.apk", 0, apk.length()).use { out ->
                        input.copyTo(out)
                        out.flush()
                        session.fsync(out)
                    }
                }
                val intent = Intent(context, UpdateInstallReceiver::class.java)
                    .setAction(ACTION_INSTALL_STATUS)
                    .putExtra(PackageInstaller.EXTRA_SESSION_ID, sessionId)
                val pending = PendingIntent.getBroadcast(
                    context,
                    sessionId,
                    intent,
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_MUTABLE,
                )
                session.commit(pending.intentSender)
            } finally {
                runCatching { session.close() }
            }
        } catch (e: Exception) {
            runCatching { installer.abandonSession(sessionId) }
            throw e
        }
    }

    private fun failureMessage(failure: VerifyFailure): String = when (failure) {
        VerifyFailure.INVALID_APK -> "The downloaded file is not a valid APK."
        VerifyFailure.SIGNER_MISMATCH ->
            "The downloaded APK was signed with a different key than the installed app " +
                "(debug or custom build). Install the release APK manually once."
        VerifyFailure.PACKAGE_MISMATCH -> "The downloaded APK belongs to a different app."
        VerifyFailure.VERSION_NOT_NEWER ->
            "This update is not newer than the installed version."
        VerifyFailure.DIGEST_MISMATCH -> "The downloaded APK failed the SHA-256 check."
    }

    // --- Install result callback (from UpdateInstallReceiver) --------------

    fun onInstallResult(sessionId: Int, status: Int, message: String?) {
        val success = status == PackageInstaller.STATUS_SUCCESS
        val failureText = if (success) {
            null
        } else {
            message?.takeIf { it.isNotBlank() } ?: "Install failed (status $status)"
        }
        deleteCachedApk()
        _installEvents.tryEmit(InstallEvent(sessionId, success, failureText))
        scope.launch {
            runCatching {
                settings.setUpdateInstallResult(if (success) "installed" else "failed:$status")
            }
        }
        debugLog?.log(
            DebugLog.Tag.APP,
            "update install result",
            "session=$sessionId status=$status",
        )
    }

    // --- HTTP helpers ------------------------------------------------------

    private data class ApiResult(
        val code: Int,
        val body: String,
        val etag: String?,
        val retryAfter: String?,
        val rateLimitReset: String?,
        val rateLimitRemaining: String? = null,
    )

    private suspend fun apiGet(url: String, ifNoneMatch: String?, token: String): ApiResult {
        var current = url
        var hops = 0
        while (true) {
            if (!UpdatePolicy.isAllowedUpdateUrl(current)) {
                throw IOException("Blocked update URL")
            }
            val builder = Request.Builder()
                .url(current)
                .header("Accept", "application/vnd.github+json")
                .header("X-GitHub-Api-Version", "2022-11-28")
                .header("User-Agent", userAgent)
            // The token is a secret: only ever send it to api.github.com.
            if (token.isNotEmpty() && UpdatePolicy.isApiGitHubUrl(current)) {
                builder.header("Authorization", "Bearer $token")
            }
            if (!ifNoneMatch.isNullOrBlank()) builder.header("If-None-Match", ifNoneMatch)
            val response = execute(baseClient, builder.get().build())
            if (response.code in REDIRECT_CODES) {
                val code = response.code
                val location = response.header("Location")
                val resolved = if (location.isNullOrBlank()) null
                else response.request.url.resolve(location)
                response.close()
                if (resolved == null) {
                    return ApiResult(code, "", null, null, null)
                }
                val next = resolved.toString()
                if (!UpdatePolicy.isAllowedUpdateUrl(next)) {
                    throw IOException("Blocked update redirect")
                }
                if (hops >= MAX_REDIRECTS) throw IOException("Too many redirects")
                hops++
                current = next
                continue
            }
            return response.use { resp ->
                ApiResult(
                    code = resp.code,
                    body = resp.body?.string().orEmpty(),
                    etag = resp.header("ETag"),
                    retryAfter = resp.header("Retry-After"),
                    rateLimitReset = resp.header("X-RateLimit-Reset"),
                    rateLimitRemaining = resp.header("X-RateLimit-Remaining"),
                )
            }
        }
    }

    private suspend fun execute(client: OkHttpClient, request: Request): Response =
        suspendCancellableCoroutine { continuation ->
            val call = client.newCall(request)
            continuation.invokeOnCancellation { runCatching { call.cancel() } }
            call.enqueue(object : Callback {
                override fun onFailure(call: Call, e: IOException) {
                    if (continuation.isActive) continuation.resumeWithException(e)
                }

                override fun onResponse(call: Call, response: Response) {
                    if (continuation.isActive) {
                        continuation.resume(response)
                    } else {
                        runCatching { response.close() }
                    }
                }
            })
        }

    private fun digestToHex(bytes: ByteArray): String {
        val hex = "0123456789abcdef"
        val out = StringBuilder(bytes.size * 2)
        for (b in bytes) {
            val v = b.toInt() and 0xFF
            out.append(hex[v ushr 4]).append(hex[v and 0x0F])
        }
        return out.toString()
    }

    companion object {
        private const val CACHE_FILE_NAME = "update_cache.json"
        private const val PART_FILE_NAME = "VoxNote-update.apk.part"
        private const val APK_FILE_NAME = "VoxNote-update.apk"
        private const val MAX_REDIRECTS = 5
        private val REDIRECT_CODES = setOf(301, 302, 303, 307, 308)
        private const val DEFAULT_EXPECTED_BYTES = 20L * 1024 * 1024
        private const val FREE_SPACE_MARGIN_BYTES = 8L * 1024 * 1024
        private const val STALE_PART_MS = 5L * 60 * 1000
        private const val STALE_APK_MS = 24L * 60 * 60 * 1000
        private const val NETWORK_BACKOFF_MS = 15L * 60 * 1000
        private const val MAX_RATE_LIMIT_BACKOFF_MS = 60L * 60 * 1000
    }
}
