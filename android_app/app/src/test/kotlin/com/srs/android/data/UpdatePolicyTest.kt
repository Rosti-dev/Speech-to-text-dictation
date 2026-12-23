package com.srs.android.data

import java.io.File
import kotlinx.serialization.decodeFromString
import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class UpdatePolicyTest {
    private val snapshotDigest =
        "sha256:af312e09086d04760374b5aed8328e43894929da5aa54431cb802480785ebb21"
    private val snapshotDigestHex =
        "af312e09086d04760374b5aed8328e43894929da5aa54431cb802480785ebb21"

    private fun readResource(name: String): String {
        val stream = javaClass.getResourceAsStream("/$name")
        if (stream != null) return stream.use { it.readBytes().toString(Charsets.UTF_8) }
        val candidates = listOf(
            File("src/test/resources/$name"),
            File("app/src/test/resources/$name"),
        )
        val file = candidates.firstOrNull { it.exists() }
            ?: error("Missing test resource $name")
        return file.readText(Charsets.UTF_8)
    }

    private fun asset(
        name: String = "VoxNote-1.0-vc3.apk",
        size: Long = 3_784_333L,
        digest: String? = null,
        url: String = "https://github.com/Rosti-dev/Speech-to-text-dictation/releases/download/v1.0.1/$name",
        updatedAt: String? = null,
    ) = GitHubAsset(
        name = name,
        size = size,
        digest = digest,
        browser_download_url = url,
        updated_at = updatedAt,
    )

    private fun release(
        tag: String = "v1.0.1",
        assets: List<GitHubAsset> = listOf(asset(name = "VoxNote-1.0-vc3.apk")),
        draft: Boolean = false,
        prerelease: Boolean = false,
    ) = GitHubRelease(
        tag_name = tag,
        draft = draft,
        prerelease = prerelease,
        assets = assets,
    )

    private fun selected(
        tag: String = "v1.0.1",
        name: String = "VoxNote-1.0-vc3.apk",
        size: Long = 1000L,
        digest: String? = null,
        updatedAt: String? = null,
    ): UpdatePolicy.SelectedRelease = UpdatePolicy.selectRelease(
        listOf(
            release(
                tag = tag,
                assets = listOf(
                    asset(name = name, size = size, digest = digest, updatedAt = updatedAt)
                ),
            )
        )
    )!!

    // --- Real GitHub snapshot ---------------------------------------------

    @Test
    fun decodesRealGithubReleasesSnapshot() {
        val json = Json { ignoreUnknownKeys = true }
        val text = readResource("github_releases_v1.json")
        val releases = json.decodeFromString<List<GitHubRelease>>(text)
        assertEquals(1, releases.size)
        val release = releases[0]
        assertEquals("v1.0", release.tag_name)
        assertFalse(release.draft)
        assertFalse(release.prerelease)
        val asset = release.assets.single()
        assertEquals("VoxNote-1.0.apk", asset.name)
        assertEquals(3784333L, asset.size)
        assertEquals(snapshotDigest, asset.digest)
        assertEquals("application/vnd.android.package-archive", asset.content_type)
        assertEquals("2026-12-17T10:32:19Z", asset.updated_at)
        assertEquals(
            "https://github.com/Rosti-dev/Speech-to-text-dictation/releases/download/v1.0/VoxNote-1.0.apk",
            asset.browser_download_url,
        )

        assertEquals(UpdatePolicy.Semver(1, 0, 0), UpdatePolicy.parseTag("v1.0"))
        assertEquals(snapshotDigestHex, UpdatePolicy.digestHex(asset.digest))
        assertTrue(UpdatePolicy.isAllowedUpdateUrl(asset.browser_download_url))

        val selected = UpdatePolicy.selectRelease(releases)
        assertNotNull(selected)
        assertEquals("v1.0", selected!!.tag)
        assertEquals(asset, selected.asset)
        assertEquals(UpdatePolicy.Semver(1, 0, 0), selected.semver)
        assertEquals("sha256:$snapshotDigestHex", selected.assetFingerprint)
    }

    // --- Semver / tag parsing ---------------------------------------------

    @Test
    fun parsesSemverTags() {
        assertEquals(UpdatePolicy.Semver(1, 0, 0), UpdatePolicy.parseTag("v1.0"))
        assertEquals(UpdatePolicy.Semver(1, 0, 0), UpdatePolicy.parseTag("V1.0"))
        assertEquals(UpdatePolicy.Semver(1, 0, 0), UpdatePolicy.parseTag("v1.0.0"))
        assertEquals(UpdatePolicy.Semver(1, 0, 0), UpdatePolicy.parseTag("1.0"))
        assertEquals(UpdatePolicy.Semver(1, 0, 1), UpdatePolicy.parseTag("v1.0.1"))
        assertEquals(UpdatePolicy.Semver(1, 2, 3), UpdatePolicy.parseTag("1.2.3"))
        assertEquals(UpdatePolicy.Semver(2, 10, 0), UpdatePolicy.parseTag("v2.10.0"))

        val sorted = listOf("v2.10.0", "1.2.3", "v1.0.1", "v1.0.0", "v1.0")
            .map { UpdatePolicy.parseTag(it)!! }
            .sorted()
        assertEquals(
            listOf(
                UpdatePolicy.Semver(1, 0, 0),
                UpdatePolicy.Semver(1, 0, 0),
                UpdatePolicy.Semver(1, 0, 1),
                UpdatePolicy.Semver(1, 2, 3),
                UpdatePolicy.Semver(2, 10, 0),
            ),
            sorted,
        )
        assertTrue(UpdatePolicy.Semver(2, 10, 0) > UpdatePolicy.Semver(2, 9, 0))
        assertTrue(UpdatePolicy.Semver(1, 0, 1) > UpdatePolicy.Semver(1, 0, 0))
    }

    @Test
    fun rejectsInvalidTags() {
        val invalid = listOf(
            "",
            "v",
            "1",
            "1.2.3.4",
            "v1.2.3-beta",
            "v1.2.3+build",
            "v1.2.x",
            "1..2",
            "v1.2.",
            "vv1.2.3",
            "v-1.2.3",
            "v1.2.3 ",
            " v1.2.3",
            "release-1.0",
            "2026-12-17",
        )
        for (tag in invalid) {
            assertNull("expected null for tag='$tag'", UpdatePolicy.parseTag(tag))
        }
    }

    // --- Asset selection ---------------------------------------------------

    @Test
    fun selectsLegacySingleApkAsset() {
        val apk = asset(name = "VoxNote-1.0.apk", size = 3_784_333L)
        assertEquals(apk, UpdatePolicy.selectApkAsset(listOf(apk)))
    }

    @Test
    fun prefersHighestVersionCodeAsset() {
        val vc2 = asset(name = "VoxNote-1.0-vc2.apk")
        val vc3 = asset(name = "VoxNote-1.0-vc3.apk")
        assertEquals(vc3, UpdatePolicy.selectApkAsset(listOf(vc2, vc3)))
        assertEquals(vc3, UpdatePolicy.selectApkAsset(listOf(vc3, vc2)))
    }

    @Test
    fun comparesVersionCodesNumerically() {
        val vc9 = asset(name = "VoxNote-1.0-vc9.apk")
        val vc10 = asset(name = "VoxNote-1.0-vc10.apk")
        assertEquals(vc10, UpdatePolicy.selectApkAsset(listOf(vc9, vc10)))
    }

    @Test
    fun prefersVersionedAssetOverPlainAsset() {
        val plain = asset(name = "VoxNote-1.0.apk")
        val versioned = asset(name = "VoxNote-1.0-vc3.apk")
        assertEquals(versioned, UpdatePolicy.selectApkAsset(listOf(plain, versioned)))
        assertEquals(versioned, UpdatePolicy.selectApkAsset(listOf(versioned, plain)))
    }

    @Test
    fun ignoresNonVoxNoteApk() {
        val other = asset(name = "OtherApp-1.0.apk")
        assertNull(UpdatePolicy.selectApkAsset(listOf(other)))
        val vox = asset(name = "VoxNote-1.0.apk")
        assertEquals(vox, UpdatePolicy.selectApkAsset(listOf(other, vox)))
    }

    @Test
    fun rejectsAmbiguousAssetNames() {
        val plainA = asset(name = "VoxNote-1.0.apk")
        val plainB = asset(name = "VoxNote-1.1.apk")
        assertNull(UpdatePolicy.selectApkAsset(listOf(plainA, plainB)))

        val vc3a = asset(name = "VoxNote-1.0-vc3.apk")
        val vc3b = asset(name = "VoxNote-1.1-vc3.apk")
        assertNull(UpdatePolicy.selectApkAsset(listOf(vc3a, vc3b)))
    }

    @Test
    fun rejectsUnsafeOrOversizedAssets() {
        val http = asset(
            name = "VoxNote-1.0-vc3.apk",
            url = "http://github.com/Rosti-dev/x/releases/download/v1/VoxNote-1.0-vc3.apk",
        )
        val evil = asset(
            name = "VoxNote-1.0-vc3.apk",
            url = "https://evil.example/VoxNote-1.0-vc3.apk",
        )
        val userinfo = asset(
            name = "VoxNote-1.0-vc3.apk",
            url = "https://user:pass@github.com/VoxNote-1.0-vc3.apk",
        )
        val oddPort = asset(
            name = "VoxNote-1.0-vc3.apk",
            url = "https://github.com:444/VoxNote-1.0-vc3.apk",
        )
        val zero = asset(name = "VoxNote-1.0-vc3.apk", size = 0L)
        val tooBig = asset(
            name = "VoxNote-1.0-vc3.apk",
            size = UpdatePolicy.MAX_APK_BYTES + 1L,
        )
        val notApk = asset(name = "VoxNote-1.0-vc3.apk.zip")
        for (a in listOf(http, evil, userinfo, oddPort, zero, tooBig, notApk)) {
            assertNull(
                "expected rejection for ${a.browser_download_url}",
                UpdatePolicy.selectApkAsset(listOf(a)),
            )
        }
        val maxOk = asset(name = "VoxNote-1.0-vc3.apk", size = UpdatePolicy.MAX_APK_BYTES)
        assertEquals(maxOk, UpdatePolicy.selectApkAsset(listOf(maxOk)))
    }

    // --- Release selection -------------------------------------------------

    @Test
    fun selectReleaseIgnoresDraftAndPrerelease() {
        val draft = release(tag = "v2.0.0", draft = true)
        val pre = release(tag = "v3.0.0", prerelease = true)
        val stable = release(tag = "v1.0.1")
        val selected = UpdatePolicy.selectRelease(listOf(draft, pre, stable))
        assertEquals("v1.0.1", selected?.tag)
        assertNull(UpdatePolicy.selectRelease(listOf(draft, pre)))
    }

    @Test
    fun selectReleasePicksHighestSemver() {
        val old = release(tag = "v1.0.0")
        val newer = release(tag = "v2.10.0")
        val middle = release(tag = "v2.9.0")
        assertEquals(
            "v2.10.0",
            UpdatePolicy.selectRelease(listOf(old, newer, middle))?.tag,
        )
        assertEquals(
            "v2.10.0",
            UpdatePolicy.selectRelease(listOf(newer, old, middle))?.tag,
        )
    }

    @Test
    fun selectReleaseKeepsFirstOnSemverTie() {
        val first = release(tag = "v1.0.1").copy(name = "first")
        val second = release(tag = "v1.0.1").copy(name = "second")
        val selected = UpdatePolicy.selectRelease(listOf(first, second))
        assertEquals("first", selected?.release?.name)
    }

    @Test
    fun selectReleaseIgnoresInvalidTagsAndMissingAssets() {
        val badTag = release(tag = "release-latest")
        val invalidTag = release(tag = "v1.0.1-beta")
        val noAsset = release(tag = "v3.0.0", assets = emptyList())
        val nonApk = release(
            tag = "v4.0.0",
            assets = listOf(asset(name = "VoxNote-1.0.apk.sha256")),
        )
        val good = release(tag = "v1.0.1")
        assertEquals(
            "v1.0.1",
            UpdatePolicy.selectRelease(listOf(badTag, invalidTag, noAsset, nonApk, good))?.tag,
        )
        assertNull(UpdatePolicy.selectRelease(listOf(badTag, invalidTag, noAsset, nonApk)))
    }

    // --- URL allowlist -----------------------------------------------------

    @Test
    fun allowsOnlyHttpsGithubHostsOnDefaultPort() {
        assertTrue(
            UpdatePolicy.isAllowedUpdateUrl(
                "https://github.com/Rosti-dev/Speech-to-text-dictation/releases/download/v1.0/VoxNote-1.0.apk"
            )
        )
        assertTrue(
            UpdatePolicy.isAllowedUpdateUrl(
                "https://api.github.com/repos/Rosti-dev/Speech-to-text-dictation/releases?per_page=30"
            )
        )
        assertTrue(
            UpdatePolicy.isAllowedUpdateUrl(
                "https://objects.githubusercontent.com/github-production-release-asset-2e65be/1/2?token=abc"
            )
        )
        assertTrue(
            UpdatePolicy.isAllowedUpdateUrl(
                "https://release-assets.githubusercontent.com/github-production-release-asset/1/2"
            )
        )
        assertTrue(
            UpdatePolicy.isAllowedUpdateUrl(
                "https://github.com:443/Rosti-dev/a.apk"
            )
        )
        assertFalse(
            UpdatePolicy.isAllowedUpdateUrl(
                "https://github.com:444/Rosti-dev/a.apk"
            )
        )
        assertFalse(
            UpdatePolicy.isAllowedUpdateUrl(
                "https://github.com:8443/Rosti-dev/a.apk"
            )
        )
        assertFalse(UpdatePolicy.isAllowedUpdateUrl("http://github.com/a.apk"))
        assertFalse(UpdatePolicy.isAllowedUpdateUrl("https://evil.example/a.apk"))
        assertFalse(UpdatePolicy.isAllowedUpdateUrl("https://github.com.evil.example/a.apk"))
        assertFalse(UpdatePolicy.isAllowedUpdateUrl("https://user:pass@github.com/a.apk"))
        assertFalse(UpdatePolicy.isAllowedUpdateUrl("https://user@github.com/a.apk"))
        assertFalse(UpdatePolicy.isAllowedUpdateUrl("not a url"))
        assertFalse(UpdatePolicy.isAllowedUpdateUrl(""))
    }

    @Test
    fun hostAllowlistIsCaseInsensitiveAndExact() {
        assertTrue(UpdatePolicy.isAllowedUpdateHost("GitHub.com"))
        assertTrue(UpdatePolicy.isAllowedUpdateHost("API.GITHUB.COM"))
        assertFalse(UpdatePolicy.isAllowedUpdateHost("github.com.evil.example"))
        assertFalse(UpdatePolicy.isAllowedUpdateHost("evilgithub.com"))
        assertFalse(UpdatePolicy.isAllowedUpdateHost(""))
    }

    // --- Digest and fingerprint -------------------------------------------

    @Test
    fun parsesDigestHex() {
        assertEquals(snapshotDigestHex, UpdatePolicy.digestHex(snapshotDigest))
        assertEquals(
            "ab".repeat(32),
            UpdatePolicy.digestHex("SHA256:" + "AB".repeat(32)),
        )
        assertNull(UpdatePolicy.digestHex(null))
        assertNull(UpdatePolicy.digestHex(""))
        assertNull(UpdatePolicy.digestHex("sha1:" + "ab".repeat(20)))
        assertNull(UpdatePolicy.digestHex("sha256:" + "ab".repeat(31)))
        assertNull(UpdatePolicy.digestHex("sha256:" + "zz".repeat(32)))
        assertNull(UpdatePolicy.digestHex("ab".repeat(32)))
    }

    @Test
    fun fingerprintUsesDigestOrFallback() {
        val withDigest = selected(digest = snapshotDigest)
        assertEquals("sha256:$snapshotDigestHex", withDigest.assetFingerprint)

        val withoutDigest = selected(
            tag = "v1.0.1",
            name = "VoxNote-1.0.apk",
            size = 1234L,
        )
        assertEquals(
            "nohash:v1.0.1:VoxNote-1.0.apk:1234:",
            withoutDigest.assetFingerprint,
        )

        val withUpdatedAt = selected(
            tag = "v1.0.1",
            name = "VoxNote-1.0.apk",
            size = 1234L,
            updatedAt = "2026-12-17T10:32:19Z",
        )
        assertEquals(
            "nohash:v1.0.1:VoxNote-1.0.apk:1234:2026-12-17T10:32:19Z",
            withUpdatedAt.assetFingerprint,
        )
    }

    @Test
    fun parsesAssetVersionCodeHint() {
        assertEquals(3L, UpdatePolicy.assetVersionCodeHint(asset(name = "VoxNote-1.0-vc3.apk")))
        assertEquals(
            10L,
            UpdatePolicy.assetVersionCodeHint(asset(name = "VoxNote-1.0-VC10.APK")),
        )
        assertEquals(42L, UpdatePolicy.assetVersionCodeHint(asset(name = "VoxNote-2.0.1-vc42.apk")))
        assertNull(UpdatePolicy.assetVersionCodeHint(asset(name = "VoxNote-1.0.apk")))
        assertNull(UpdatePolicy.assetVersionCodeHint(asset(name = "VoxNote-1.0-vc.apk")))
        assertNull(UpdatePolicy.assetVersionCodeHint(asset(name = "VoxNote-1.0-vc3.apk.zip")))
        assertNull(UpdatePolicy.assetVersionCodeHint(asset(name = "VoxNote-1.0-vc-3.apk")))
        assertNull(
            UpdatePolicy.assetVersionCodeHint(
                asset(name = "VoxNote-1.0-vc99999999999999999999.apk")
            )
        )
    }

    @Test
    fun hashesSignerBytes() {
        val a = byteArrayOf(1, 2, 3)
        val b = byteArrayOf(4, 5, 6)
        assertEquals(
            setOf(HostTls.sha256Hex(a), HostTls.sha256Hex(b)),
            UpdatePolicy.signerSha256Set(listOf(a, b, a)),
        )
        assertTrue(UpdatePolicy.signerSha256Set(emptyList()).isEmpty())
    }

    // --- Availability ------------------------------------------------------

    @Test
    fun decidesUpToDateWhenInstalledDigestMatches() {
        val sel = selected(name = "VoxNote-1.0.apk", digest = snapshotDigest)
        assertEquals(
            UpdatePolicy.Availability.UP_TO_DATE,
            UpdatePolicy.decideAvailability(
                installedSha256 = snapshotDigestHex,
                lastSeenFingerprint = null,
                lastSeenVersionCode = 0L,
                installedVersionCode = 3L,
                selected = sel,
            ),
        )
        assertEquals(
            UpdatePolicy.Availability.AVAILABLE,
            UpdatePolicy.decideAvailability(
                installedSha256 = "00".repeat(32),
                lastSeenFingerprint = null,
                lastSeenVersionCode = 0L,
                installedVersionCode = 3L,
                selected = sel,
            ),
        )
    }

    @Test
    fun decidesByLastSeenFingerprintAndVersionCode() {
        val sel = selected(name = "VoxNote-1.0.apk") // no digest, no vc hint
        val fingerprint = sel.assetFingerprint
        assertEquals(
            UpdatePolicy.Availability.UP_TO_DATE,
            UpdatePolicy.decideAvailability(
                installedSha256 = null,
                lastSeenFingerprint = fingerprint,
                lastSeenVersionCode = 3L,
                installedVersionCode = 3L,
                selected = sel,
            ),
        )
        assertEquals(
            UpdatePolicy.Availability.UP_TO_DATE,
            UpdatePolicy.decideAvailability(
                installedSha256 = null,
                lastSeenFingerprint = fingerprint,
                lastSeenVersionCode = 2L,
                installedVersionCode = 3L,
                selected = sel,
            ),
        )
        assertEquals(
            UpdatePolicy.Availability.AVAILABLE,
            UpdatePolicy.decideAvailability(
                installedSha256 = null,
                lastSeenFingerprint = fingerprint,
                lastSeenVersionCode = 4L,
                installedVersionCode = 3L,
                selected = sel,
            ),
        )
        assertEquals(
            UpdatePolicy.Availability.AVAILABLE,
            UpdatePolicy.decideAvailability(
                installedSha256 = null,
                lastSeenFingerprint = fingerprint,
                lastSeenVersionCode = 0L,
                installedVersionCode = 3L,
                selected = sel,
            ),
        )
        assertEquals(
            UpdatePolicy.Availability.AVAILABLE,
            UpdatePolicy.decideAvailability(
                installedSha256 = null,
                lastSeenFingerprint = "different",
                lastSeenVersionCode = 3L,
                installedVersionCode = 3L,
                selected = sel,
            ),
        )
    }

    @Test
    fun decidesAvailableWhenNothingKnown() {
        val sel = selected(name = "VoxNote-1.0.apk")
        assertEquals(
            UpdatePolicy.Availability.AVAILABLE,
            UpdatePolicy.decideAvailability(
                installedSha256 = null,
                lastSeenFingerprint = null,
                lastSeenVersionCode = 0L,
                installedVersionCode = 3L,
                selected = sel,
            ),
        )
        assertEquals(
            UpdatePolicy.Availability.AVAILABLE,
            UpdatePolicy.decideAvailability(
                installedSha256 = null,
                lastSeenFingerprint = "",
                lastSeenVersionCode = 0L,
                installedVersionCode = 3L,
                selected = sel,
            ),
        )
    }

    @Test
    fun decidesByDigestWhenAssetHasDigest() {
        val sel = selected(name = "VoxNote-1.0.apk", digest = "sha256:" + "cd".repeat(32))
        // Same installed hash as the asset digest wins over a different last seen.
        assertEquals(
            UpdatePolicy.Availability.UP_TO_DATE,
            UpdatePolicy.decideAvailability(
                installedSha256 = "cd".repeat(32),
                lastSeenFingerprint = "different",
                lastSeenVersionCode = 1L,
                installedVersionCode = 3L,
                selected = sel,
            ),
        )
        assertEquals(
            UpdatePolicy.Availability.AVAILABLE,
            UpdatePolicy.decideAvailability(
                installedSha256 = "00".repeat(32),
                lastSeenFingerprint = "different",
                lastSeenVersionCode = 1L,
                installedVersionCode = 3L,
                selected = sel,
            ),
        )
    }

    @Test
    fun decidesUpToDateFromAssetVersionCodeHint() {
        val vc3 = selected(name = "VoxNote-1.0-vc3.apk")
        assertEquals(
            UpdatePolicy.Availability.UP_TO_DATE,
            UpdatePolicy.decideAvailability(null, null, 0L, 3L, vc3),
        )
        assertEquals(
            UpdatePolicy.Availability.UP_TO_DATE,
            UpdatePolicy.decideAvailability(null, null, 0L, 4L, vc3),
        )
        val vc4 = selected(name = "VoxNote-1.0-vc4.apk")
        assertEquals(
            UpdatePolicy.Availability.AVAILABLE,
            UpdatePolicy.decideAvailability(null, null, 0L, 3L, vc4),
        )
        val vc10 = selected(name = "VoxNote-1.0-vc10.apk")
        assertEquals(
            UpdatePolicy.Availability.AVAILABLE,
            UpdatePolicy.decideAvailability(null, null, 0L, 9L, vc10),
        )
        assertEquals(
            UpdatePolicy.Availability.UP_TO_DATE,
            UpdatePolicy.decideAvailability(null, null, 0L, 10L, vc10),
        )
        val upper = selected(name = "VoxNote-1.0-VC7.APK")
        assertEquals(
            UpdatePolicy.Availability.UP_TO_DATE,
            UpdatePolicy.decideAvailability(null, null, 0L, 7L, upper),
        )
    }

    @Test
    fun decidesNewerVersionedAssetAvailableEvenWithLastSeen() {
        val vc4 = selected(name = "VoxNote-1.0-vc4.apk")
        assertEquals(
            UpdatePolicy.Availability.AVAILABLE,
            UpdatePolicy.decideAvailability(
                installedSha256 = null,
                lastSeenFingerprint = vc4.assetFingerprint,
                lastSeenVersionCode = 4L,
                installedVersionCode = 3L,
                selected = vc4,
            ),
        )
    }

    // --- verifyDownloadedApk ----------------------------------------------

    private val pkg = "com.srs.android"
    private val signerA = "aa".repeat(32)
    private val signerB = "bb".repeat(32)
    private val signerC = "cc".repeat(32)

    private fun verify(
        expectedPackage: String = pkg,
        actualPackage: String = pkg,
        remoteVersionCode: Long = 4L,
        installedVersionCode: Long = 3L,
        installedSigners: Set<String> = setOf(signerA),
        archiveSigners: Set<String>? = setOf(signerA),
        fileSha: String? = signerB,
        expectedFileSha: String? = signerB,
    ): UpdatePolicy.VerifyFailure? = UpdatePolicy.verifyDownloadedApk(
        expectedPackage = expectedPackage,
        actualPackage = actualPackage,
        remoteVersionCode = remoteVersionCode,
        installedVersionCode = installedVersionCode,
        installedSignerSha256s = installedSigners,
        archiveSignerSha256s = archiveSigners,
        fileSha256 = fileSha,
        expectedFileSha256 = expectedFileSha,
    )

    @Test
    fun verifiesValidDownloadedApk() {
        assertNull(verify())
        assertNull(verify(expectedFileSha = null, fileSha = null))
        assertNull(verify(expectedFileSha = null, fileSha = signerC))
        assertNull(
            verify(
                installedSigners = setOf(signerA, signerB),
                archiveSigners = setOf(signerB, signerA),
            )
        )
    }

    @Test
    fun supportsLongVersionCodes() {
        assertNull(
            verify(
                remoteVersionCode = 5_000_000_000L,
                installedVersionCode = 4_999_999_999L,
            )
        )
        assertEquals(
            UpdatePolicy.VerifyFailure.VERSION_NOT_NEWER,
            verify(
                remoteVersionCode = 5_000_000_000L,
                installedVersionCode = 5_000_000_000L,
            )
        )
        assertEquals(
            UpdatePolicy.VerifyFailure.VERSION_NOT_NEWER,
            verify(
                remoteVersionCode = 4_999_999_999L,
                installedVersionCode = 5_000_000_000L,
            )
        )
    }

    @Test
    fun rejectsSignerMismatch() {
        assertEquals(
            UpdatePolicy.VerifyFailure.SIGNER_MISMATCH,
            verify(installedSigners = setOf(signerA), archiveSigners = setOf(signerC)),
        )
        assertEquals(
            UpdatePolicy.VerifyFailure.SIGNER_MISMATCH,
            verify(installedSigners = setOf(signerA), archiveSigners = setOf(signerA, signerC)),
        )
        assertEquals(
            UpdatePolicy.VerifyFailure.SIGNER_MISMATCH,
            verify(installedSigners = setOf(signerA, signerC), archiveSigners = setOf(signerA)),
        )
        assertEquals(
            UpdatePolicy.VerifyFailure.SIGNER_MISMATCH,
            verify(installedSigners = setOf(signerA), archiveSigners = null),
        )
        assertEquals(
            UpdatePolicy.VerifyFailure.SIGNER_MISMATCH,
            verify(installedSigners = setOf(signerA), archiveSigners = emptySet()),
        )
        assertEquals(
            UpdatePolicy.VerifyFailure.SIGNER_MISMATCH,
            verify(installedSigners = emptySet(), archiveSigners = setOf(signerA)),
        )
        assertEquals(
            UpdatePolicy.VerifyFailure.SIGNER_MISMATCH,
            verify(installedSigners = emptySet(), archiveSigners = emptySet()),
        )
        // A different app package must not hide a signer mismatch.
        assertEquals(
            UpdatePolicy.VerifyFailure.SIGNER_MISMATCH,
            verify(
                actualPackage = "com.evil.app",
                installedSigners = setOf(signerA),
                archiveSigners = setOf(signerC),
            ),
        )
    }

    @Test
    fun rejectsPackageMismatch() {
        assertEquals(
            UpdatePolicy.VerifyFailure.PACKAGE_MISMATCH,
            verify(actualPackage = "com.evil.app"),
        )
    }

    @Test
    fun rejectsVersionNotNewer() {
        assertEquals(
            UpdatePolicy.VerifyFailure.VERSION_NOT_NEWER,
            verify(remoteVersionCode = 3L, installedVersionCode = 3L),
        )
        assertEquals(
            UpdatePolicy.VerifyFailure.VERSION_NOT_NEWER,
            verify(remoteVersionCode = 2L, installedVersionCode = 3L),
        )
    }

    @Test
    fun checksDigestWhenPresent() {
        assertEquals(
            UpdatePolicy.VerifyFailure.DIGEST_MISMATCH,
            verify(fileSha = signerC, expectedFileSha = signerB),
        )
        assertEquals(
            UpdatePolicy.VerifyFailure.DIGEST_MISMATCH,
            verify(fileSha = null, expectedFileSha = signerB),
        )
        assertNull(verify(fileSha = signerB.uppercase(), expectedFileSha = signerB))
    }
}
