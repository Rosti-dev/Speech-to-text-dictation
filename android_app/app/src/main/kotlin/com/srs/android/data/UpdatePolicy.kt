package com.srs.android.data

import kotlinx.serialization.Serializable
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import java.util.Locale

/** One GitHub release as returned by GET /repos/{owner}/{repo}/releases. */
@Serializable
data class GitHubRelease(
    val tag_name: String = "",
    val name: String? = null,
    val html_url: String = "",
    val published_at: String? = null,
    val body: String? = null,
    val draft: Boolean = false,
    val prerelease: Boolean = false,
    val assets: List<GitHubAsset> = emptyList(),
)

/** One release asset. `digest` is "sha256:<hex>" when GitHub provides it. */
@Serializable
data class GitHubAsset(
    val name: String = "",
    val size: Long = 0,
    val digest: String? = null,
    val browser_download_url: String = "",
    val content_type: String? = null,
    val updated_at: String? = null,
    /** GitHub API asset endpoint; needed to download assets of private repos. */
    val url: String? = null,
)

/** Cached releases response for conditional requests (ETag + body). */
@Serializable
data class UpdateCache(
    val etag: String? = null,
    val body: String = "",
    val repo: String = "",
    val authorized: Boolean = false,
)

/**
 * Pure-JVM rules for the in-app updater: which GitHub release and APK asset
 * may be offered, where downloads may come from, and whether a downloaded
 * APK may be installed over the running app.
 *
 * The running app keeps versionName "1.0" across patch releases, so every
 * decision after download relies on the APK's versionCode and signing
 * certificate, never on the tag or file name alone.
 */
object UpdatePolicy {
    const val DEFAULT_REPO = "Rosti-dev/Speech-to-text-dictation"
    const val MAX_APK_BYTES = 100_000_000L

    /** Minimum spacing between automatic update checks. */
    const val AUTO_CHECK_INTERVAL_MS = 24L * 60 * 60 * 1000

    /**
     * Minimum spacing between on-open (foreground) checks. The daily job still
     * runs at [AUTO_CHECK_INTERVAL_MS]; this only lets an app launch re-check
     * the Releases ETag more often so a freshly replaced release asset is
     * noticed on the next open instead of up to a day later.
     */
    const val ON_OPEN_CHECK_INTERVAL_MS = 15L * 60 * 1000

    /**
     * True when the daily check window allows a check: the backoff/rate-limit
     * gate passed and either no check ran yet or [minIntervalMs] elapsed.
     */
    fun autoCheckDue(
        lastCheckAtMs: Long,
        nextAllowedAtMs: Long,
        nowMs: Long,
        minIntervalMs: Long = AUTO_CHECK_INTERVAL_MS,
    ): Boolean = nowMs >= nextAllowedAtMs &&
        (lastCheckAtMs <= 0L || nowMs - lastCheckAtMs >= minIntervalMs)

    /** No capture, call, meeting, keyboard, bubble recording or service anchor is active. */
    fun canInstallNow(
        recording: Boolean,
        meetingActive: Boolean,
        meetingFinishing: Boolean,
        callActive: Boolean,
        imeVisible: Boolean,
        bubbleRecording: Boolean,
        anchorClaimed: Boolean,
    ): Boolean = !recording &&
        !meetingActive &&
        !meetingFinishing &&
        !callActive &&
        !imeVisible &&
        !bubbleRecording &&
        !anchorClaimed

    enum class AutoInstallAction { NONE, INSTALL, WAIT }

    /**
     * Decide what an automatic (non-user-initiated) install pass should do.
     * NONE when nothing is ready, auto-install is off, or the target is
     * blocked; INSTALL only when it is safe and the app is in the background;
     * otherwise WAIT.
     */
    fun autoInstallAction(
        ready: Boolean,
        autoInstall: Boolean,
        blocked: Boolean,
        safeNow: Boolean,
        appVisible: Boolean,
    ): AutoInstallAction {
        if (!ready || !autoInstall || blocked) return AutoInstallAction.NONE
        return if (safeNow && !appVisible) AutoInstallAction.INSTALL else AutoInstallAction.WAIT
    }

    /** Notify about a downloaded ready update once per target versionCode. */
    fun shouldNotifyReady(targetVersionCode: Long, notifiedVersionCode: Long): Boolean =
        targetVersionCode > 0 && targetVersionCode != notifiedVersionCode

    private val REPO_SEGMENT_REGEX = Regex("""^[A-Za-z0-9_.-]+$""")

    private val ALLOWED_HOSTS = setOf(
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    )

    private val TAG_REGEX = Regex("""^[vV]?([0-9]+)\.([0-9]+)(?:\.([0-9]+))?$""")
    private val VC_SUFFIX_REGEX = Regex("""-vc([0-9]+)\.apk$""", RegexOption.IGNORE_CASE)
    private val DIGEST_REGEX = Regex("""^sha256:([0-9a-fA-F]{64})$""", RegexOption.IGNORE_CASE)

    /** Numeric X.Y.Z version; missing patch in a tag becomes 0. */
    data class Semver(val major: Int, val minor: Int, val patch: Int) : Comparable<Semver> {
        override fun compareTo(other: Semver): Int {
            if (major != other.major) return major.compareTo(other.major)
            if (minor != other.minor) return minor.compareTo(other.minor)
            return patch.compareTo(other.patch)
        }
    }

    data class SelectedRelease(
        val release: GitHubRelease,
        val semver: Semver,
        val asset: GitHubAsset,
    ) {
        val tag: String get() = release.tag_name
        val assetFingerprint: String get() = UpdatePolicy.assetFingerprint(this)
    }

    enum class Availability { UP_TO_DATE, AVAILABLE }

    enum class VerifyFailure {
        INVALID_APK,
        SIGNER_MISMATCH,
        PACKAGE_MISMATCH,
        VERSION_NOT_NEWER,
        DIGEST_MISMATCH,
    }

    /**
     * Normalize user input to "owner/name".
     *
     * Accepts "owner/name", "github.com/owner/name",
     * "https://github.com/owner/name", an optional trailing slash and an
     * optional single trailing ".git". Rejects other hosts, schemes, extra
     * or empty path segments, repeated ".git" suffixes, whitespace, empty
     * input and invalid segments. Null when invalid.
     */
    fun normalizeRepo(raw: String): String? {
        var s = raw.trim()
        if (s.isEmpty() || s.any { it.isWhitespace() }) return null
        val lower = s.lowercase(Locale.ROOT)
        val hadHost: Boolean
        when {
            lower.startsWith("https://") -> {
                s = s.substring("https://".length)
                if (!s.lowercase(Locale.ROOT).startsWith("github.com/")) return null
                s = s.substring("github.com".length)
                hadHost = true
            }
            lower == "github.com" -> return null
            lower.startsWith("github.com/") -> {
                s = s.substring("github.com".length)
                hadHost = true
            }
            s.contains("://") -> return null
            else -> hadHost = false
        }
        if (hadHost) {
            // Exactly one slash separates the host from the owner segment.
            if (!s.startsWith("/")) return null
            s = s.substring(1)
        }
        if (s.endsWith("/")) s = s.dropLast(1)
        if (s.isEmpty()) return null
        val segments = s.split('/')
        if (segments.size != 2) return null
        if (segments.any { it.isEmpty() }) return null
        val owner = segments[0]
        var name = segments[1]
        if (name.endsWith(".git", ignoreCase = true)) {
            name = name.dropLast(".git".length)
        }
        if (name.endsWith(".git", ignoreCase = true)) return null
        if (name.isEmpty()) return null
        for (segment in listOf(owner, name)) {
            if (segment == "." || segment == "..") return null
            if (segment.all { it == '.' }) return null
            if (!REPO_SEGMENT_REGEX.matches(segment)) return null
        }
        return "$owner/$name"
    }

    /** Stored preference value to effective repository ("owner/name"). */
    fun effectiveRepo(raw: String): String = normalizeRepo(raw) ?: DEFAULT_REPO

    private fun requireRepo(repo: String): String =
        requireNotNull(normalizeRepo(repo)) { "Invalid repository: $repo" }

    /** GitHub Releases API URL for a normalized repository. */
    fun releasesUrl(repo: String): String =
        "https://api.github.com/repos/${requireRepo(repo)}/releases?per_page=30"

    /** Browser URL for a normalized repository. */
    fun repoWebUrl(repo: String): String = "https://github.com/${requireRepo(repo)}"

    /**
     * Token validation: an empty string means "clear the token"; a non-empty
     * token must consist only of printable ASCII characters without spaces
     * (0x21..0x7E), so it can never inject headers or break OkHttp.
     */
    fun isValidToken(token: String): Boolean {
        if (token.isEmpty()) return true
        return token.all { it.code in 0x21..0x7E }
    }

    /**
     * True only for a GitHub release page URL of [repo]:
     * https://github.com/<repo>/releases[/...], default port, no userinfo.
     */
    fun isAllowedReleaseWebUrl(url: String, repo: String): Boolean {
        val normalized = normalizeRepo(repo) ?: return false
        val parsed = url.toHttpUrlOrNull() ?: return false
        if (parsed.scheme != "https") return false
        if (parsed.port != 443) return false
        if (parsed.username.isNotEmpty() || parsed.password.isNotEmpty()) return false
        if (parsed.host.lowercase(Locale.ROOT) != "github.com") return false
        val path = parsed.encodedPath
        val prefix = "/$normalized/releases"
        return path == prefix || path.startsWith("$prefix/")
    }

    /** Parse vX.Y or vX.Y.Z (leading v/V optional, no other suffixes). */
    fun parseTag(tag: String): Semver? {
        val match = TAG_REGEX.matchEntire(tag) ?: return null
        val major = match.groupValues[1].toIntOrNull() ?: return null
        val minor = match.groupValues[2].toIntOrNull() ?: return null
        val patchRaw = match.groupValues[3]
        val patch = if (patchRaw.isEmpty()) 0 else (patchRaw.toIntOrNull() ?: return null)
        return Semver(major, minor, patch)
    }

    /**
     * Pick the Android APK asset from one release.
     *
     * A candidate must be a VoxNote-*.apk of a sane size from an allowlisted
     * HTTPS GitHub host. Versioned names (VoxNote-<versionName>-vc<versionCode>.apk)
     * win; the highest versionCode is chosen and a tie is ambiguous (null).
     * Without versioned names exactly one candidate is accepted, otherwise null.
     */
    fun selectApkAsset(assets: List<GitHubAsset>): GitHubAsset? {
        val candidates = assets.filter { asset ->
            val name = asset.name
            name.endsWith(".apk", ignoreCase = true) &&
                name.startsWith("VoxNote-", ignoreCase = true) &&
                asset.size in 1..MAX_APK_BYTES &&
                (isAllowedUpdateUrl(asset.browser_download_url) ||
                    (asset.url != null && isApiGitHubUrl(asset.url)))
        }
        if (candidates.isEmpty()) return null
        val versioned = candidates.mapNotNull { asset ->
            val vc = assetVersionCodeHint(asset) ?: return@mapNotNull null
            asset to vc
        }
        if (versioned.isNotEmpty()) {
            val highest = versioned.maxOf { it.second }
            val best = versioned.filter { it.second == highest }
            return if (best.size == 1) best[0].first else null
        }
        return candidates.singleOrNull()
    }

    /**
     * Pick the newest non-draft, non-prerelease release with a semver tag and
     * a usable APK asset. A semver tie keeps the first release in the input.
     */
    fun selectRelease(releases: List<GitHubRelease>): SelectedRelease? {
        var best: SelectedRelease? = null
        for (release in releases) {
            if (release.draft || release.prerelease) continue
            val semver = parseTag(release.tag_name) ?: continue
            val asset = selectApkAsset(release.assets) ?: continue
            val candidate = SelectedRelease(release, semver, asset)
            val current = best
            if (current == null || candidate.semver > current.semver) {
                best = candidate
            }
        }
        return best
    }

    fun isAllowedUpdateHost(host: String): Boolean =
        host.lowercase(Locale.ROOT) in ALLOWED_HOSTS

    /** HTTPS on the default port, no userinfo, allowlisted host. */
    fun isAllowedUpdateUrl(url: String): Boolean {
        val parsed = url.toHttpUrlOrNull() ?: return false
        if (parsed.scheme != "https") return false
        if (parsed.port != 443) return false
        if (parsed.username.isNotEmpty() || parsed.password.isNotEmpty()) return false
        return isAllowedUpdateHost(parsed.host)
    }

    /** True only for the GitHub API host over HTTPS on port 443 (no userinfo). */
    fun isApiGitHubUrl(url: String): Boolean {
        val parsed = url.toHttpUrlOrNull() ?: return false
        if (parsed.scheme != "https") return false
        if (parsed.port != 443) return false
        if (parsed.username.isNotEmpty() || parsed.password.isNotEmpty()) return false
        return parsed.host.lowercase(Locale.ROOT) == "api.github.com"
    }

    /**
     * Download URL for an asset. With a token and a GitHub API asset URL
     * (api.github.com only), the API endpoint is preferred (private-repo
     * downloads need it); otherwise the allowlisted browser download URL.
     * Null when neither is allowed, and always null if the asset has no
     * usable URL.
     */
    fun downloadUrlFor(asset: GitHubAsset, hasToken: Boolean): String? {
        if (hasToken) {
            val api = asset.url
            if (api != null && isApiGitHubUrl(api)) return api
        }
        val browser = asset.browser_download_url
        return if (isAllowedUpdateUrl(browser)) browser else null
    }

    /** "sha256:<64 hex>" (prefix case-insensitive) becomes lowercase hex; else null. */
    fun digestHex(digest: String?): String? {
        val raw = digest ?: return null
        val match = DIGEST_REGEX.matchEntire(raw) ?: return null
        return match.groupValues[1].lowercase(Locale.ROOT)
    }

    /**
     * Version code encoded in a versioned asset name
     * (VoxNote-<versionName>-vc<versionCode>.apk); null for legacy/other names.
     */
    fun assetVersionCodeHint(asset: GitHubAsset): Long? =
        VC_SUFFIX_REGEX.find(asset.name)?.groupValues?.get(1)?.toLongOrNull()

    /** Lowercase SHA-256 hex of each signer certificate's encoded bytes. */
    fun signerSha256Set(signerBytes: List<ByteArray>): Set<String> =
        signerBytes.map { HostTls.sha256Hex(it) }.toSet()

    /**
     * Stable identity of a selected asset for "already seen" persistence.
     * When [repo] is non-empty it is prepended ("owner/name|...") so the same
     * asset name/digest from another configured repository cannot collide.
     */
    fun assetFingerprint(selected: SelectedRelease, repo: String = ""): String {
        val base = digestHex(selected.asset.digest)?.let { "sha256:$it" }
            ?: "nohash:${selected.release.tag_name}:${selected.asset.name}:" +
            "${selected.asset.size}:${selected.asset.updated_at ?: ""}"
        return if (repo.isEmpty()) base else "$repo|$base"
    }

    /**
     * UP_TO_DATE when the selected APK's content hash equals the installed
     * APK, or when the versioned asset name already says its versionCode is
     * not newer than the installed app, or when this exact asset was already
     * seen and its versionCode is not newer than the installed app.
     * Otherwise an update is AVAILABLE.
     */
    fun decideAvailability(
        installedSha256: String?,
        lastSeenFingerprint: String?,
        lastSeenVersionCode: Long,
        installedVersionCode: Long,
        selected: SelectedRelease,
        repo: String = "",
    ): Availability {
        val digest = digestHex(selected.asset.digest)
        if (digest != null && installedSha256 != null &&
            digest.equals(installedSha256, ignoreCase = true)
        ) {
            return Availability.UP_TO_DATE
        }
        val hint = assetVersionCodeHint(selected.asset)
        if (hint != null && hint <= installedVersionCode) {
            return Availability.UP_TO_DATE
        }
        if (lastSeenFingerprint == assetFingerprint(selected, repo) &&
            lastSeenVersionCode > 0 &&
            lastSeenVersionCode <= installedVersionCode
        ) {
            return Availability.UP_TO_DATE
        }
        return Availability.AVAILABLE
    }

    /**
     * Verify a downloaded APK before handing it to PackageInstaller.
     * Returns null when installable, otherwise the first failed check.
     */
    fun verifyDownloadedApk(
        expectedPackage: String,
        actualPackage: String,
        remoteVersionCode: Long,
        installedVersionCode: Long,
        installedSignerSha256s: Set<String>,
        archiveSignerSha256s: Set<String>?,
        fileSha256: String?,
        expectedFileSha256: String?,
    ): VerifyFailure? {
        if (archiveSignerSha256s.isNullOrEmpty() || installedSignerSha256s.isEmpty() ||
            archiveSignerSha256s != installedSignerSha256s
        ) {
            return VerifyFailure.SIGNER_MISMATCH
        }
        if (expectedPackage != actualPackage) {
            return VerifyFailure.PACKAGE_MISMATCH
        }
        if (remoteVersionCode <= installedVersionCode) {
            return VerifyFailure.VERSION_NOT_NEWER
        }
        if (expectedFileSha256 != null &&
            (fileSha256 == null || !fileSha256.equals(expectedFileSha256, ignoreCase = true))
        ) {
            return VerifyFailure.DIGEST_MISMATCH
        }
        return null
    }
}
