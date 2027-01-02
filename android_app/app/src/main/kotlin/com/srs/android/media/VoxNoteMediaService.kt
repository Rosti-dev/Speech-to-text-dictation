package com.srs.android.media

import android.content.Intent
import android.media.MediaDescription
import android.media.MediaMetadata
import android.media.browse.MediaBrowser
import android.media.session.MediaSession
import android.media.session.PlaybackState
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.service.media.MediaBrowserService
import android.view.KeyEvent
import com.srs.android.R
import com.srs.android.SrsApplication
import com.srs.android.audio.DriveDictation
import com.srs.android.data.DebugLog

/**
 * Android Auto media-browser surface for hands-free driving dictation.
 *
 * Android Auto does not mirror arbitrary phone apps and the Car App Library
 * has no notes/dictation category. A sideloaded media app (Android Auto
 * developer mode, "Unknown sources") is the supported way for VoxNote to
 * appear in the car: this service publishes one playable item ("Dictate to
 * Notes") and a MediaSession whose play/pause/stop controls drive
 * [DriveDictation]. Selecting the item starts recording; selecting it again
 * (or the pause/stop transport control or a media button) ends it,
 * transcribes through the host and saves a note.
 *
 * The service is exported because Android Auto's media client runs in another
 * process; the browse tree only exposes the single "dictate" item.
 */
class VoxNoteMediaService : MediaBrowserService() {
    private var session: MediaSession? = null
    private val handler = Handler(Looper.getMainLooper())

    private val idleHide = Runnable {
        runCatching { session?.isActive = false }
    }

    private val callback = object : MediaSession.Callback() {
        override fun onPlayFromMediaId(mediaId: String?, extras: Bundle?) {
            if (mediaId == ITEM_DICTATE) {
                log("media item selected", "id=$mediaId")
                DriveDictation.onPlayToggle(SrsApplication.instance)
            }
        }

        // Transport play only starts; it must never toggle a recording off.
        override fun onPlay() {
            DriveDictation.onPlay(SrsApplication.instance)
        }

        override fun onPause() {
            DriveDictation.onStopRequest(SrsApplication.instance)
        }

        override fun onStop() {
            DriveDictation.onStopRequest(SrsApplication.instance)
        }

        // The platform default returns false here, so steering-wheel and
        // headset buttons would be ignored without this.
        override fun onMediaButtonEvent(mediaButtonIntent: Intent): Boolean {
            @Suppress("DEPRECATION")
            val event = mediaButtonIntent.getParcelableExtra(Intent.EXTRA_KEY_EVENT) as? KeyEvent
            if (mediaButtonIntent.action == Intent.ACTION_MEDIA_BUTTON && event != null) {
                val action = if (event.action == KeyEvent.ACTION_DOWN) event.keyCode else -1
                when (action) {
                    KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE,
                    KeyEvent.KEYCODE_HEADSETHOOK -> {
                        if (event.repeatCount == 0) {
                            DriveDictation.onPlayToggle(SrsApplication.instance)
                        }
                        return true
                    }
                    KeyEvent.KEYCODE_MEDIA_PLAY -> {
                        DriveDictation.onPlay(SrsApplication.instance)
                        return true
                    }
                    KeyEvent.KEYCODE_MEDIA_PAUSE,
                    KeyEvent.KEYCODE_MEDIA_STOP -> {
                        DriveDictation.onStopRequest(SrsApplication.instance)
                        return true
                    }
                }
            }
            return super.onMediaButtonEvent(mediaButtonIntent)
        }
    }

    override fun onCreate() {
        super.onCreate()
        val s = MediaSession(this, "VoxNote")
        s.setCallback(callback)
        s.setFlags(
            MediaSession.FLAG_HANDLES_MEDIA_BUTTONS or
                MediaSession.FLAG_HANDLES_TRANSPORT_CONTROLS
        )
        session = s
        sessionToken = s.sessionToken
        DriveDictation.setListener { updateSession(it) }
    }

    override fun onDestroy() {
        handler.removeCallbacksAndMessages(null)
        // Never leave a drive capture running when the car surface goes away:
        // stop it (upload continues under the foreground anchor).
        runCatching { DriveDictation.onCarSurfaceDestroyed(SrsApplication.instance) }
        DriveDictation.setListener(null)
        runCatching { session?.release() }
        session = null
        super.onDestroy()
    }

    override fun onGetRoot(
        clientPackageName: String,
        clientUid: Int,
        rootHints: Bundle?,
    ): MediaBrowserService.BrowserRoot {
        // Sideloaded personal app: the browse tree only exposes one playable
        // "dictate" item, so any media client (Android Auto's gearhead app,
        // Assistant, media-button widgets) may connect. The client name is
        // logged for diagnostics.
        log("media root request", "client=$clientPackageName")
        return MediaBrowserService.BrowserRoot(ROOT_ID, null)
    }

    override fun onLoadChildren(
        parentId: String,
        result: Result<List<MediaBrowser.MediaItem>>,
    ) {
        if (parentId != ROOT_ID) {
            result.sendResult(emptyList())
            return
        }
        val icon = Uri.parse("android.resource://$packageName/${R.drawable.ic_mic}")
        val description = MediaDescription.Builder()
            .setMediaId(ITEM_DICTATE)
            .setTitle(getString(R.string.drive_item_dictate))
            .setSubtitle("VoxNote")
            .setIconUri(icon)
            .build()
        result.sendResult(
            listOf(
                MediaBrowser.MediaItem(
                    description,
                    MediaBrowser.MediaItem.FLAG_PLAYABLE,
                )
            )
        )
    }

    private fun updateSession(st: DriveDictation.Status) {
        val s = session ?: return
        handler.removeCallbacks(idleHide)
        val title = when {
            st.titleRes == null -> "VoxNote"
            st.titleArg != null -> getString(st.titleRes, st.titleArg)
            else -> getString(st.titleRes)
        }
        val metadata = MediaMetadata.Builder()
            .putString(MediaMetadata.METADATA_KEY_TITLE, title)
            .putString(MediaMetadata.METADATA_KEY_DISPLAY_TITLE, title)
            .putString(MediaMetadata.METADATA_KEY_ARTIST, "VoxNote")
            .putString(MediaMetadata.METADATA_KEY_DISPLAY_SUBTITLE, "VoxNote")
            .build()
        val playbackState = when (st.state) {
            DriveDictation.State.RECORDING -> PlaybackState.Builder()
                .setState(PlaybackState.STATE_PLAYING, 0L, 1f)
                .setActions(
                    PlaybackState.ACTION_PAUSE or PlaybackState.ACTION_STOP or
                        PlaybackState.ACTION_PLAY_PAUSE or PlaybackState.ACTION_PLAY
                )
                .build()
            DriveDictation.State.UPLOADING -> PlaybackState.Builder()
                .setState(PlaybackState.STATE_BUFFERING, 0L, 1f)
                .setActions(PlaybackState.ACTION_STOP or PlaybackState.ACTION_PAUSE)
                .build()
            DriveDictation.State.IDLE -> PlaybackState.Builder()
                .setState(PlaybackState.STATE_PAUSED, 0L, 1f)
                .setActions(
                    PlaybackState.ACTION_PLAY or PlaybackState.ACTION_PLAY_PAUSE or
                        PlaybackState.ACTION_PLAY_FROM_MEDIA_ID
                )
                .build()
        }
        runCatching {
            s.setMetadata(metadata)
            s.setPlaybackState(playbackState)
            if (st.state == DriveDictation.State.IDLE) {
                if (st.titleRes != null) {
                    // Keep the result ("Saved to Notes: ...") visible briefly.
                    s.isActive = true
                    handler.postDelayed(idleHide, RESULT_HIDE_MS)
                } else {
                    s.isActive = false
                }
            } else {
                s.isActive = true
            }
        }
    }

    private fun log(message: String, detail: String) {
        runCatching {
            SrsApplication.instance.debugLog.log(DebugLog.Tag.APP, "AA $message", detail)
        }
    }

    companion object {
        const val ROOT_ID = "voxnote_root"
        const val ITEM_DICTATE = "voxnote_dictate"
        private const val RESULT_HIDE_MS = 8_000L
    }
}
