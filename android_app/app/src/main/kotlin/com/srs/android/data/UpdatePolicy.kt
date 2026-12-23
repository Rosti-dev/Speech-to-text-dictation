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
)

/** Cached releases response for conditional requests (ETag + body). */
@Serializable
data class UpdateCache(
    val etag: String? = null,
    val body: String = "",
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
    const val UPDATE_REPO = "Rosti-dev/Speech-to-text-dictation"
    const val RELEASES_URL = "https://api.github.com/repos/$UPDATE_REPO/releases"
    const val MAX_APK_BYTES = 100_000_000L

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
                isAllowedUpdateUrl(asset.browser_download_url)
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

    /** Stable identity of a selected asset for "already seen" persistence. */
    fun assetFingerprint(selected: SelectedRelease): String =
        digestHex(selected.asset.digest)?.let { "sha256:$it" }
            ?: "nohash:${selected.release.tag_name}:${selected.asset.name}:" +
            "${selected.asset.size}:${selected.asset.updated_at ?: ""}"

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
        if (lastSeenFingerprint == selected.assetFingerprint &&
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
