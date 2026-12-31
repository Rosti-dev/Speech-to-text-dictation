package com.srs.android.update

import android.app.PendingIntent
import android.app.job.JobInfo
import android.app.job.JobScheduler
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInfo
import android.content.pm.PackageInstaller
import android.content.pm.PackageManager
import android.os.Build
import com.srs.android.BuildConfig
import com.srs.android.SrsApplication
import com.srs.android.data.DebugLog
import com.srs.android.data.GitHubRelease
import com.srs.android.data.SettingsStore
import com.srs.android.data.UpdateCache
import com.srs.android.data.UpdateCheckState
import com.srs.android.data.UpdatePolicy
import com.srs.android.data.UpdatePolicy.AutoInstallAction
import com.srs.android.data.UpdatePolicy.SelectedRelease
import com.srs.android.data.UpdatePolicy.VerifyFailure
import com.srs.android.data.UpdateStatePolicy
import com.srs.android.data.UpdateStatePolicy.UpdateStartupEffect
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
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
        data class Ready(
            val targetVersionCode: Long,
            val targetName: String,
        ) : InstallOutcome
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
        val aborted: Boolean = false,
        val awaitingUser: Boolean = false,
    )

    private val store = UpdateStore(context)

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
    private val installMutex = Mutex()
    private val retryMutex = Mutex()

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

    /** Delete leftover partial downloads (older than 5 min) and stale cached APKs (older than 7 days). */
    suspend fun cleanupCache() {
        downloadMutex.withLock { cleanupCacheLocked() }
    }

    private fun cleanupCacheLocked() {
        cleanupDone = true
        runCatching {
            val now = System.currentTimeMillis()
            val ready = store.readReady()
            if (ready != null) {
                val stale = ready.downloadedAtMs <= 0L ||
                    now - ready.downloadedAtMs > STALE_READY_MS ||
                    ready.targetVersionCode <= BuildConfig.VERSION_CODE.toLong()
                if (stale) {
                    store.clearReady()
                    runCatching { File(ready.apkPath).delete() }
                }
            }
            val currentReadyPath = store.readReady()?.apkPath
            val dir = updatesDir
            if (!dir.isDirectory) return@runCatching
            val partCutoff = now - STALE_PART_MS
            val apkCutoff = now - STALE_APK_MS
            val files = dir.listFiles() ?: return@runCatching
            for (file in files) {
                if (!file.isFile) continue
                when {
                    file.name.endsWith(".part") && file.lastModified() < partCutoff ->
                        runCatching { file.delete() }
                    file.name.endsWith(".apk") &&
                        file.absolutePath != currentReadyPath &&
                        file.lastModified() < apkCutoff ->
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
        val path = store.readReady()?.apkPath?.takeIf { it.isNotBlank() } ?: return
        runCatching { File(path).delete() }
    }

    /** Drop the cached releases response after the update source changes. */
    fun clearCache() {
        runCatching { cacheFile.delete() }
    }

    // --- Startup reconciliation + UI helpers --------------------------------

    /**
     * Synchronous, idempotent startup reconciliation against the persisted
     * update state. Called once from the ViewModel init (SharedPreferences +
     * pure logic); returns the one-shot effects to apply.
     */
    @Synchronized
    fun reconcileStartupSync(): List<UpdateStartupEffect> {
        val result = runCatching {
            val record = store.readStartupRecord()
            val now = System.currentTimeMillis()
            val res = UpdateStatePolicy.reconcileStartup(
                state = record,
                currentVc = BuildConfig.VERSION_CODE.toLong(),
                currentName = BuildConfig.VERSION_NAME,
                nowMs = now,
            )
            store.writeStartupRecord(res.record)
            res
        }.getOrNull() ?: return emptyList()
        if (result.effects.any {
                it is UpdateStartupEffect.Updated || it is UpdateStartupEffect.NotInstalled
            }
        ) {
            store.pendingSessionId = 0
            deleteCachedApk()
            store.clearReady()
            UpdateNotifier.cancel(context, UpdateNotifier.NOTIF_UPDATE_READY)
            UpdateNotifier.cancel(context, UpdateNotifier.NOTIF_INSTALL_CONFIRM)
            cancelWake()
        }
        if (result.effects.any { it is UpdateStartupEffect.Updated }) {
            // An applied update clears any stale "Update available" summary;
            // Settings should report "Up to date" until the next check.
            runCatching {
                runBlocking {
                    settings.setUpdateLastCheckOutcome("uptodate", BuildConfig.VERSION_NAME)
                    settings.clearUpdateAvailableInfo()
                }
            }
        }
        debugLog?.log(
            DebugLog.Tag.APP,
            "update startup reconcile",
            "effects=${result.effects.joinToString(",") { it.javaClass.simpleName }} " +
                "baseline=${result.record.baselineVersionCode}",
        )
        return result.effects
    }

    /** Cheaply validated ready record for the settings UI (no hashing). */
    fun readyForUi(): UpdateStore.ReadyRecord? {
        val ready = store.readReady() ?: return null
        // "awaiting_user" is still an installable ready record: the user was
        // prompted for that exact session, and the Settings UI / Manual Install
        // path must keep working if the foreground retry does not run.
        if (ready.state != "ready" &&
            ready.state != "cancelled" &&
            ready.state != "awaiting_user"
        ) {
            return null
        }
        if (ready.targetVersionCode <= BuildConfig.VERSION_CODE.toLong()) return null
        val file = File(ready.apkPath)
        if (!file.isFile || file.length() <= 0L) return null
        return ready
    }

    /** Human build label for a persisted ReadyRecord (old records stored the tag). */
    private fun readyLabel(ready: UpdateStore.ReadyRecord): String =
        UpdateStatePolicy.readyLabel(ready.targetName, ready.tag, ready.targetVersionCode)

    fun installedShaOrNull(): String? = runCatching { installedApkSha256() }.getOrNull()

    fun pendingState(): String = store.readStartupRecord().pendingState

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

    /**
     * Download and verify the selected release, then persist a ReadyRecord.
     * Does NOT start an install session (see [installReady]).
     */
    suspend fun downloadUpdate(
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
            // Unique per download so a ready record's APK is never
            // overwritten by a concurrent background download.
            val unique = Integer.toHexString(fingerprint.hashCode()) +
                "-" + System.currentTimeMillis()
            val baseName = "VoxNote-update-$unique.apk"
            val part = File(dir, "$baseName.part")
            val apk = File(dir, baseName)
            try {
                ensureCleanupLocked()
                if (!canRequestInstalls()) {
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
                // Persist before writing the ready record so a later failed
                // install still suppresses re-downloading this asset.
                runCatching {
                    settings.setUpdateSeen(fingerprint, archive.versionCode)
                }
                val targetName = UpdateStatePolicy.versionLabel(archive.versionCode)
                val previousReady = store.readReady()
                if (previousReady != null) {
                    store.clearReady()
                    val previousPath = previousReady.apkPath
                    if (previousPath.isNotBlank() && previousPath != apk.absolutePath) {
                        runCatching { File(previousPath).delete() }
                    }
                }
                store.writeReady(
                    UpdateStore.ReadyRecord(
                        targetVersionCode = archive.versionCode,
                        targetName = targetName,
                        tag = selected.release.tag_name,
                        assetName = asset.name,
                        repo = repo,
                        apkPath = apk.absolutePath,
                        apkSha256 = fileSha,
                        expectedSha = expectedSha,
                        size = apk.length(),
                        downloadedAtMs = System.currentTimeMillis(),
                        state = "ready",
                    )
                )
                return@withContext InstallOutcome.Ready(archive.versionCode, targetName)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                runCatching { part.delete() }
                debugLog?.logError("update failed", e)
                InstallOutcome.Error(e.message ?: "Update failed.")
            }
        }
    }

    /** Verify the persisted ReadyRecord and start the install when allowed. */
    suspend fun installReady(userInitiated: Boolean): InstallOutcome =
        commitReady(userInitiated = userInitiated, allowWhileVisible = false)

    private suspend fun commitReady(
        userInitiated: Boolean,
        allowWhileVisible: Boolean,
    ): InstallOutcome = installMutex.withLock {
        withContext(Dispatchers.IO) {
            val ready = store.readReady()
                ?: return@withContext invalidReady()
            val targetVc = ready.targetVersionCode
            val installedVc = BuildConfig.VERSION_CODE.toLong()
            val apk = File(ready.apkPath)
            if (targetVc <= installedVc) {
                store.clearReady()
                runCatching { apk.delete() }
                return@withContext InstallOutcome.Error(
                    "The downloaded update is no longer valid. Check again."
                )
            }
            if (!apk.isFile || apk.length() <= 0L) return@withContext invalidReady(apk)
            val fileSha = fileSha256(apk)
            if (fileSha == null || !fileSha.equals(ready.apkSha256, ignoreCase = true)) {
                return@withContext invalidReady(apk)
            }
            val archive = inspectArchive(apk)
            if (archive == null || archive.versionCode != targetVc) {
                return@withContext invalidReady(apk)
            }
            val failure = UpdatePolicy.verifyDownloadedApk(
                expectedPackage = context.packageName,
                actualPackage = archive.packageName,
                remoteVersionCode = archive.versionCode,
                installedVersionCode = installedVc,
                installedSignerSha256s = installedSignerSha256s(),
                archiveSignerSha256s = archive.signers,
                fileSha256 = fileSha,
                expectedFileSha256 = ready.expectedSha,
            )
            if (failure != null) {
                store.clearReady()
                runCatching { apk.delete() }
                if (failure == VerifyFailure.VERSION_NOT_NEWER) {
                    return@withContext InstallOutcome.UpToDate(ready.tag)
                }
                return@withContext InstallOutcome.Error(failureMessage(failure), failure)
            }
            if (!userInitiated && !allowWhileVisible &&
                store.readStartupRecord().pendingState == "awaiting_user"
            ) {
                // The user is confirming that exact session; do not abandon it.
                return@withContext InstallOutcome.Ready(targetVc, readyLabel(ready))
            }
            if (!canRequestInstalls()) return@withContext InstallOutcome.NeedPermission
            val blocked = targetVc <= store.blockedVersion
            if (!userInitiated && !allowWhileVisible) {
                val action = UpdatePolicy.autoInstallAction(
                    ready = true,
                    autoInstall = runCatching { settings.loadUpdateAutoInstall() }
                        .getOrDefault(false),
                    blocked = blocked,
                    safeNow = !SrsApplication.instance.isCaptureBusyForUpdate(),
                    appVisible = SrsApplication.instance.hasVisibleActivity,
                )
                if (action != AutoInstallAction.INSTALL) {
                    return@withContext InstallOutcome.Ready(targetVc, readyLabel(ready))
                }
            } else if (userInitiated) {
                if (store.blockedVersion == targetVc) store.blockedVersion = 0L
            }
            val busy = SrsApplication.instance.isCaptureBusyForUpdate()
            if (!InstallGate.tryStartCommit(busy)) {
                return@withContext if (userInitiated) {
                    InstallOutcome.Error("Finish the recording first.")
                } else {
                    InstallOutcome.Ready(targetVc, readyLabel(ready))
                }
            }
            try {
                val now = System.currentTimeMillis()
                // Persist pendingState="committed" immediately after taking the
                // gate and before any session work, so a stale-gate check can
                // only ever observe "committed" during a real commit. The
                // session id is written in onSessionCreated before commit().
                val current = store.readStartupRecord()
                store.writeStartupRecord(
                    current.copy(
                        pendingFromVc = installedVc,
                        pendingTargetVc = targetVc,
                        pendingTargetName = ready.targetName,
                        pendingAtMs = now,
                        pendingState = "committed",
                    )
                )
                val oldSession = store.pendingSessionId
                if (oldSession != 0) {
                    runCatching {
                        context.packageManager.packageInstaller.abandonSession(oldSession)
                    }
                    store.pendingSessionId = 0
                }
                val sessionId = installApk(apk) { sid ->
                    // Persist the session id BEFORE session.commit(): the
                    // process may be killed right after.
                    store.pendingSessionId = sid
                }
                store.resetWakeCount()
                // A lost installer status broadcast must not block the
                // microphone/gate forever; the ready record stays for retry.
                scope.launch {
                    delay(COMMIT_BACKSTOP_MS)
                    installMutex.withLock {
                        if (store.pendingSessionId == sessionId &&
                            store.readStartupRecord().pendingState == "committed" &&
                            InstallGate.isCommitted
                        ) {
                            InstallGate.release()
                            store.pendingSessionId = 0
                            store.clearPending()
                            if (store.readReady() != null) store.setReadyState("ready")
                            runCatching {
                                UpdateNotifier.cancel(context, UpdateNotifier.NOTIF_INSTALL_CONFIRM)
                            }
                            _installEvents.tryEmit(
                                InstallEvent(
                                    sessionId = sessionId,
                                    success = false,
                                    message = "The installer did not answer.",
                                    aborted = true,
                                )
                            )
                        }
                    }
                }
                InstallOutcome.Installing
            } catch (e: CancellationException) {
                InstallGate.release()
                store.clearPending()
                throw e
            } catch (e: Exception) {
                InstallGate.release()
                store.clearPending()
                debugLog?.logError("update install failed", e)
                InstallOutcome.Error(e.message ?: "Could not start the installer.")
            }
        }
    }

    private fun invalidReady(apk: File? = null): InstallOutcome.Error {
        store.clearReady()
        if (apk != null) runCatching { apk.delete() }
        return InstallOutcome.Error("The downloaded update is no longer valid. Check again.")
    }

    private fun canRequestInstalls(): Boolean =
        runCatching { context.packageManager.canRequestPackageInstalls() }.getOrDefault(false)

    private fun fileSha256(file: File): String? = runCatching {
        val md = MessageDigest.getInstance("SHA-256")
        FileInputStream(file).use { input ->
            val buffer = ByteArray(64 * 1024)
            while (true) {
                val n = input.read(buffer)
                if (n < 0) break
                if (n > 0) md.update(buffer, 0, n)
            }
        }
        digestToHex(md.digest())
    }.getOrNull()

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

    /**
     * Create, fill and commit a full-install session. [onSessionCreated] runs
     * right before `session.commit(...)` so the caller can persist the pending
     * record (state + session id) before the process may be killed.
     */
    private fun installApk(apk: File, onSessionCreated: (Int) -> Unit): Int {
        val installer = context.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(
            PackageInstaller.SessionParams.MODE_FULL_INSTALL
        ).apply {
            setSize(apk.length())
            if (Build.VERSION.SDK_INT >= 31) {
                setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
            }
            if (Build.VERSION.SDK_INT >= 33) {
                setAppPackageName(context.packageName)
                setPackageSource(PackageInstaller.PACKAGE_SOURCE_DOWNLOADED_FILE)
            }
            setInstallReason(PackageManager.INSTALL_REASON_USER)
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
                onSessionCreated(sessionId)
                session.commit(pending.intentSender)
            } finally {
                runCatching { session.close() }
            }
        } catch (e: Exception) {
            runCatching { installer.abandonSession(sessionId) }
            throw e
        }
        return sessionId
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

    // --- Install callbacks (from UpdateInstallReceiver) ---------------------

    fun onInstallResult(sessionId: Int, status: Int, message: String?) {
        val expected = store.pendingSessionId
        if ((expected != 0 && sessionId != expected) ||
            (expected == 0 && status != PackageInstaller.STATUS_SUCCESS)
        ) {
            debugLog?.log(
                DebugLog.Tag.APP,
                "stale install status ignored",
                "session=$sessionId expected=$expected status=$status",
            )
            return
        }
        InstallGate.release()
        val pending = store.readStartupRecord()
        val targetVc = pending.pendingTargetVc
        val targetName = pending.pendingTargetName.ifBlank { BuildConfig.VERSION_NAME }
        val fromVc = pending.pendingFromVc
        when (status) {
            PackageInstaller.STATUS_SUCCESS -> {
                if (targetVc > 0L) {
                    store.writeStartupRecord(
                        pending.copy(
                            pendingFromVc = 0,
                            pendingTargetVc = 0,
                            pendingTargetName = "",
                            pendingAtMs = 0,
                            pendingState = "",
                            blockedVersion = if (pending.blockedVersion == targetVc) {
                                0
                            } else {
                                pending.blockedVersion
                            },
                            noticeFromVc = fromVc,
                            noticeToVc = targetVc,
                            noticeName = targetName,
                        )
                    )
                } else {
                    store.setPendingState("")
                }
                store.pendingSessionId = 0
                deleteCachedApk()
                store.clearReady()
                cancelWake()
                UpdateNotifier.cancel(context, UpdateNotifier.NOTIF_UPDATE_READY)
                UpdateNotifier.cancel(context, UpdateNotifier.NOTIF_INSTALL_CONFIRM)
                _installEvents.tryEmit(InstallEvent(sessionId, true, null))
            }
            PackageInstaller.STATUS_FAILURE_ABORTED -> {
                if (store.readReady() != null) store.setReadyState("cancelled")
                store.setPendingState("")
                store.pendingSessionId = 0
                UpdateNotifier.cancel(context, UpdateNotifier.NOTIF_INSTALL_CONFIRM)
                if (targetVc > 0L) store.blockedVersion = targetVc
                _installEvents.tryEmit(
                    InstallEvent(
                        sessionId = sessionId,
                        success = false,
                        message = "The installation was cancelled.",
                        aborted = true,
                    )
                )
            }
            else -> {
                deleteCachedApk()
                store.clearReady()
                store.setPendingState("")
                store.pendingSessionId = 0
                UpdateNotifier.cancel(context, UpdateNotifier.NOTIF_INSTALL_CONFIRM)
                if (targetVc > 0L) store.blockedVersion = targetVc
                cancelWake()
                val failureText = message?.takeIf { it.isNotBlank() }
                    ?: "Install failed (status $status)"
                _installEvents.tryEmit(InstallEvent(sessionId, false, failureText))
            }
        }
        debugLog?.log(
            DebugLog.Tag.APP,
            "update install result",
            "session=$sessionId status=$status target=$targetVc",
        )
    }

    /**
     * The installer needs user confirmation. Launch it directly when a
     * VoxNote screen is visible; otherwise post a notification that opens
     * MainActivity (never the raw installer intent) so the gate is re-checked
     * while visible.
     */
    fun onPendingUserAction(sessionId: Int, confirmIntent: Intent?) {
        val expected = store.pendingSessionId
        if (expected == 0 || sessionId != expected) {
            debugLog?.log(
                DebugLog.Tag.APP,
                "stale install status ignored",
                "session=$sessionId expected=$expected status=pending_user_action",
            )
            return
        }
        InstallGate.release()
        val pending = store.readStartupRecord()
        val targetVc = pending.pendingTargetVc
        val targetName = pending.pendingTargetName.ifBlank { BuildConfig.VERSION_NAME }
        store.setPendingState("awaiting_user")
        val ready = store.readReady()
        if (ready != null && ready.targetVersionCode == targetVc) {
            store.setReadyState("awaiting_user")
        }
        if (targetVc > 0L) store.notifiedVersion = targetVc
        if (confirmIntent == null) {
            _installEvents.tryEmit(
                InstallEvent(
                    sessionId = sessionId,
                    success = false,
                    message = "Install confirmation could not be opened",
                )
            )
            return
        }
        val visible = runCatching { SrsApplication.instance.hasVisibleActivity }
            .getOrDefault(false)
        var launched = false
        if (visible) {
            launched = runCatching {
                context.startActivity(
                    Intent(confirmIntent).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                )
                true
            }.getOrDefault(false)
        }
        if (!launched) {
            runCatching { UpdateNotifier.showInstallConfirm(context, targetName) }
        }
        _installEvents.tryEmit(
            InstallEvent(sessionId, false, null, awaitingUser = true)
        )
        debugLog?.log(
            DebugLog.Tag.APP,
            "update pending user action",
            "session=$sessionId visible=$visible launched=$launched",
        )
    }

    /** Called on app foreground: re-verify cached state and retry an awaiting install. */
    suspend fun onAppForegrounded() {
        runCatching { store.resetWakeCount() }
        runCatching {
            // Serialize with commitReady: the gate is taken, then
            // pendingState="committed" persisted, under installMutex.
            installMutex.withLock {
                if (InstallGate.isCommitted &&
                    store.readStartupRecord().pendingState != "committed"
                ) {
                    // Stale gate after a process/flow hiccup: no committed install.
                    InstallGate.release()
                }
            }
        }
        runCatching { downloadMutex.withLock { cleanupCacheLocked() } }
        runCatching { retryAwaitingInstall() }
    }

    /** Called when the app goes to the background: try an automatic install. */
    suspend fun onAppBackgrounded() {
        maybeAutoInstall()
    }

    /**
     * Idempotent, main-safe retry for an awaiting_user confirmation. The
     * previous PackageInstaller session (its dialog is gone or behind the
     * notification) is abandoned and the verified APK re-committed through the
     * same atomic gate; while the app is visible commitReady launches the
     * system confirmation dialog directly and the PENDING_USER_ACTION
     * broadcast drives it. A Ready outcome clears awaiting_user so the UI
     * never stays on "Waiting for your confirmation".
     */
    suspend fun retryAwaitingInstall() = retryMutex.withLock {
        val pending = store.readStartupRecord()
        if (pending.pendingState != "awaiting_user") return@withLock
        if (InstallGate.isCommitted) return@withLock
        if (BuildConfig.VERSION_CODE.toLong() >= pending.pendingTargetVc) return@withLock
        val ready = store.readReady()
        if (ready == null || ready.targetVersionCode != pending.pendingTargetVc) return@withLock
        if (ready.state != "ready" && ready.state != "awaiting_user") return@withLock
        // The old session is abandoned unconditionally: even while its
        // PackageInstaller session reports active, the user is coming back
        // through MainActivity/notification, which does not re-open that
        // dialog. commitReady re-launches it while visible (and re-posts the
        // notification when backgrounded).
        runCatching {
            UpdateNotifier.cancel(context, UpdateNotifier.NOTIF_INSTALL_CONFIRM)
        }
        val oldSession = store.pendingSessionId
        if (oldSession != 0) {
            runCatching { context.packageManager.packageInstaller.abandonSession(oldSession) }
            store.pendingSessionId = 0
        }
        store.setPendingState("")
        val outcome = commitReady(userInitiated = false, allowWhileVisible = true)
        when (outcome) {
            InstallOutcome.Installing -> {
                // commitReady persisted pendingState="committed"; the
                // PENDING_USER_ACTION broadcast updates it while visible and
                // the re-launched dialog drives the session.
            }
            is InstallOutcome.Ready -> {
                // Capture busy / auto-install not allowed: never leave
                // awaiting_user orphaned. The ready record stays usable for
                // the next manual or automatic install.
                store.setPendingState("")
                if (store.readReady() != null) store.setReadyState("ready")
                runCatching {
                    UpdateNotifier.cancel(context, UpdateNotifier.NOTIF_INSTALL_CONFIRM)
                }
            }
            is InstallOutcome.Error -> {
                store.setPendingState("")
                if (store.readReady() != null) store.setReadyState("ready")
                runCatching {
                    UpdateNotifier.cancel(context, UpdateNotifier.NOTIF_INSTALL_CONFIRM)
                }
            }
            InstallOutcome.NeedPermission, is InstallOutcome.UpToDate -> {
                store.setPendingState("")
                if (store.readReady() != null) store.setReadyState("ready")
                runCatching {
                    UpdateNotifier.cancel(context, UpdateNotifier.NOTIF_INSTALL_CONFIRM)
                }
            }
        }
    }

    /**
     * Auto-install pass (background, job or after download): installs only
     * when auto-install is on, nothing is capturing and no screen is visible;
     * otherwise notifies once per target version when auto-install is off.
     */
    suspend fun maybeAutoInstall() {
        // The user is confirming an exact session; leave everything alone.
        if (store.readStartupRecord().pendingState == "awaiting_user") return
        val ready = store.readReady()
        if (ready == null) {
            cancelWake()
            return
        }
        val installedVc = BuildConfig.VERSION_CODE.toLong()
        if (ready.targetVersionCode <= installedVc) {
            deleteCachedApk()
            store.clearReady()
            cancelWake()
            return
        }
        val autoInstall = runCatching { settings.loadUpdateAutoInstall() }.getOrDefault(false)
        val blocked = ready.targetVersionCode <= store.blockedVersion
        if (blocked) {
            cancelWake()
            if (!autoInstall &&
                UpdatePolicy.shouldNotifyReady(ready.targetVersionCode, store.notifiedVersion)
            ) {
                UpdateNotifier.showUpdateReady(context, readyLabel(ready))
                store.notifiedVersion = ready.targetVersionCode
            }
            return
        }
        val safeNow = !SrsApplication.instance.isCaptureBusyForUpdate()
        val appVisible = SrsApplication.instance.hasVisibleActivity
        val action = UpdatePolicy.autoInstallAction(
            ready = true,
            autoInstall = autoInstall,
            blocked = blocked,
            safeNow = safeNow,
            appVisible = appVisible,
        )
        when (action) {
            AutoInstallAction.INSTALL -> {
                val outcome = installReady(userInitiated = false)
                if (outcome is InstallOutcome.Ready) {
                    // Capture/visibility race: retry sooner or stop waiting.
                    if (SrsApplication.instance.hasVisibleActivity) cancelWake()
                    else scheduleWake(WAKE_DELAY_MS)
                }
            }
            AutoInstallAction.WAIT -> {
                if (!safeNow) {
                    val n = store.wakeCount + 1
                    store.wakeCount = n
                    scheduleWake(
                        minLatencyMs = minOf(
                            WAKE_DELAY_MS shl n.coerceAtMost(4),
                            WAKE_MAX_DELAY_MS,
                        )
                    )
                } else {
                    cancelWake()
                }
            }
            AutoInstallAction.NONE -> {
                cancelWake()
                if (UpdatePolicy.shouldNotifyReady(ready.targetVersionCode, store.notifiedVersion)) {
                    UpdateNotifier.showUpdateReady(context, readyLabel(ready))
                    store.notifiedVersion = ready.targetVersionCode
                }
            }
        }
    }

    // --- JobScheduler + background check ------------------------------------

    private fun jobScheduler(): JobScheduler? =
        runCatching { context.getSystemService(JobScheduler::class.java) }.getOrNull()

    fun schedulePeriodic(enabled: Boolean) {
        val js = jobScheduler() ?: return
        runCatching {
            if (enabled) {
                if (js.getPendingJob(JOB_PERIODIC) != null) return@runCatching
                val job = JobInfo.Builder(
                    JOB_PERIODIC,
                    ComponentName(context, UpdateCheckJobService::class.java),
                )
                    .setPeriodic(UpdatePolicy.AUTO_CHECK_INTERVAL_MS)
                    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                    .setPersisted(true)
                    .build()
                js.schedule(job)
            } else {
                js.cancel(JOB_PERIODIC)
            }
        }
    }

    /**
     * Read the persisted auto-check preference off the main thread and apply
     * it. This is the canonical path: callers never pass a possibly stale
     * in-memory value.
     */
    fun reschedulePeriodicFromStoredSetting() {
        scope.launch {
            runCatching {
                val enabled = settings.loadUpdateAutoCheck()
                schedulePeriodic(enabled)
                if (!enabled) cancelWake()
            }
        }
    }

    private fun scheduleWake(minLatencyMs: Long = WAKE_DELAY_MS) {
        val js = jobScheduler() ?: return
        runCatching {
            // Re-schedule so a changed backoff latency takes effect.
            js.cancel(JOB_WAKE)
            val job = JobInfo.Builder(
                JOB_WAKE,
                ComponentName(context, UpdateCheckJobService::class.java),
            )
                .setMinimumLatency(minLatencyMs)
                .build()
            js.schedule(job)
        }
    }

    fun cancelWake() {
        runCatching { store.resetWakeCount() }
        val js = jobScheduler() ?: return
        runCatching { js.cancel(JOB_WAKE) }
    }

    @Suppress("UNUSED_PARAMETER")
    fun onAutoCheckChanged(enabled: Boolean) {
        // Re-read the stored preference: the caller's argument may be stale
        // against a concurrent Settings toggle.
        reschedulePeriodicFromStoredSetting()
    }

    fun onAutoInstallChanged(enabled: Boolean) {
        if (!enabled) {
            cancelWake()
        } else {
            scope.launch { runCatching { maybeAutoInstall() } }
        }
    }

    /** Entry point for [UpdateCheckJobService]. */
    suspend fun runJob(jobId: Int) {
        when (jobId) {
            JOB_WAKE -> maybeAutoInstall()
            JOB_PERIODIC -> {
                runScheduledCheck()
                maybeAutoInstall()
            }
        }
    }

    /** Daily background check (no UI): check, download if allowed, then auto-install. */
    suspend fun runScheduledCheck() {
        val autoCheck = runCatching { settings.loadUpdateAutoCheck() }.getOrDefault(false)
        if (!autoCheck) {
            cancelWake()
            return
        }
        val state = runCatching { settings.loadUpdateCheckState() }.getOrNull() ?: return
        val now = System.currentTimeMillis()
        // A 24h periodic job may fire slightly early; allow a 1h tolerance so
        // it is never skipped and never drifts to 48h.
        val periodicMinInterval = UpdatePolicy.AUTO_CHECK_INTERVAL_MS - 60L * 60 * 1000
        if (!UpdatePolicy.autoCheckDue(
                state.lastCheckAtMs,
                state.nextAllowedAtMs,
                now,
                minIntervalMs = periodicMinInterval,
            )
        ) {
            return
        }
        val existingReady = store.readReady()
        if (existingReady != null) {
            if (existingReady.targetVersionCode <= BuildConfig.VERSION_CODE.toLong()) {
                deleteCachedApk()
                store.clearReady()
                cancelWake()
            } else if (existingReady.targetVersionCode > store.blockedVersion) {
                // Actionable ready record: auto-install is the only useful
                // next step; no need to re-check GitHub Releases.
                maybeAutoInstall()
                return
            }
            // A blocked ready record falls through to checkLatest() so a
            // newer release can be discovered. Its APK/record stay until a
            // new download replaces them.
        }
        val outcome = try {
            checkLatest()
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            CheckOutcome.Error(e.message ?: "Update check failed")
        }
        persistOutcome(outcome)
        when (outcome) {
            is CheckOutcome.Available -> {
                if (!canRequestInstalls()) {
                    val targetVc = UpdatePolicy.assetVersionCodeHint(outcome.selected.asset) ?: 1L
                    if (UpdatePolicy.shouldNotifyReady(targetVc, store.notifiedVersion)) {
                        UpdateNotifier.showUpdateReady(
                            context,
                            UpdateStatePolicy.versionLabel(targetVc),
                        )
                        store.notifiedVersion = targetVc
                    }
                    return
                }
                when (val install = downloadUpdate(
                    selected = outcome.selected,
                    repo = outcome.repo,
                    token = outcome.token,
                    onProgress = { _, _ -> },
                )) {
                    is InstallOutcome.Ready,
                    InstallOutcome.Installing,
                    is InstallOutcome.NeedPermission,
                    is InstallOutcome.UpToDate,
                    is InstallOutcome.Error -> {
                        if (install is InstallOutcome.Ready || install is InstallOutcome.Installing) {
                            maybeAutoInstall()
                        } else if (install is InstallOutcome.UpToDate) {
                            deleteCachedApk()
                            store.clearReady()
                            runCatching {
                                settings.setUpdateLastCheckOutcome("uptodate", install.tag)
                                settings.clearUpdateAvailableInfo()
                            }
                        }
                    }
                }
            }
            is CheckOutcome.UpToDate -> {
                deleteCachedApk()
                store.clearReady()
                cancelWake()
            }
            is CheckOutcome.Error -> {
                // Quiet background failure; the outcome is persisted for Settings.
            }
        }
    }

    /** Persist the last check outcome and the available release info for the UI. */
    suspend fun persistOutcome(outcome: CheckOutcome) {
        runCatching {
            when (outcome) {
                is CheckOutcome.UpToDate -> {
                    settings.setUpdateLastCheckOutcome("uptodate", outcome.tag)
                    settings.clearUpdateAvailableInfo()
                }
                is CheckOutcome.Available -> {
                    val releaseJson = json.encodeToString(
                        GitHubRelease.serializer(),
                        outcome.selected.release,
                    )
                    settings.setUpdateLastCheckOutcome("available", outcome.selected.tag)
                    settings.setUpdateAvailableInfo(
                        releaseJson,
                        outcome.selected.asset.name,
                        outcome.repo,
                    )
                }
                is CheckOutcome.Error -> {
                    settings.setUpdateLastCheckOutcome("error", outcome.message)
                    settings.clearUpdateAvailableInfo()
                }
            }
        }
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
        private const val MAX_REDIRECTS = 5
        private val REDIRECT_CODES = setOf(301, 302, 303, 307, 308)
        private const val DEFAULT_EXPECTED_BYTES = 20L * 1024 * 1024
        private const val FREE_SPACE_MARGIN_BYTES = 8L * 1024 * 1024
        private const val STALE_PART_MS = 5L * 60 * 1000
        private const val STALE_APK_MS = 7L * 24 * 60 * 60 * 1000
        private const val STALE_READY_MS = 7L * 24 * 60 * 60 * 1000
        private const val NETWORK_BACKOFF_MS = 15L * 60 * 1000
        private const val MAX_RATE_LIMIT_BACKOFF_MS = 60L * 60 * 1000

        const val JOB_PERIODIC = 0x5A17
        const val JOB_WAKE = 0x5A18
        private const val WAKE_DELAY_MS = 60_000L
        private const val WAKE_MAX_DELAY_MS = 15L * 60_000L
        private const val COMMIT_BACKSTOP_MS = 30_000L
    }
}
