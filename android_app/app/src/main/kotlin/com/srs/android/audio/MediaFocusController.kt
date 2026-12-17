package com.srs.android.audio

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import com.srs.android.data.DebugLog

/**
 * Optional "pause media while recording" behaviour (Settings toggle).
 *
 * Requests a transient audio focus for the whole recording session, so music
 * and podcasts pause when capture starts and resume when it stops. Owners are
 * reference-counted by token: a meeting that rotates segments every few
 * minutes keeps one focus request alive instead of abandoning and re-requesting
 * it on every segment. While the device is already in a call mode the
 * controller stays out of Telecom's way and requests nothing.
 *
 * All methods are idempotent and safe from any thread.
 */
class MediaFocusController(
    context: Context,
    private val enabled: () -> Boolean,
    private val debugLog: DebugLog? = null,
) {
    private val audioManager = context.getSystemService(AudioManager::class.java)
    private val owners = linkedSetOf<String>()
    private var focusRequest: AudioFocusRequest? = null

    @Synchronized
    fun acquire(owner: String) {
        if (!enabled()) return
        if (owner in owners) return
        if (focusRequest != null) {
            // A request is already held for this session; share it.
            owners.add(owner)
            return
        }
        val am = audioManager ?: return
        if (AudioSourceSelector.isCallMode(am.mode)) {
            // Do not add an owner without focus; a later non-call owner must
            // still be able to request focus.
            debugLog?.log(DebugLog.Tag.RECORDER, "media focus skipped", "reason=call_mode owner=$owner")
            return
        }
        // EXCLUSIVE is the docs' recommended transient mode for recording and
        // speech recognition: playback pauses and notification beeps stay quiet.
        val request = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_EXCLUSIVE)
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build()
            )
            .setAcceptsDelayedFocusGain(false)
            .setWillPauseWhenDucked(true)
            .setOnAudioFocusChangeListener { }
            .build()
        val result = runCatching { am.requestAudioFocus(request) }.getOrDefault(AudioManager.AUDIOFOCUS_REQUEST_FAILED)
        if (result == AudioManager.AUDIOFOCUS_REQUEST_GRANTED) {
            focusRequest = request
            owners.add(owner)
            debugLog?.log(DebugLog.Tag.RECORDER, "media focus acquired", "owner=$owner")
        } else {
            debugLog?.log(DebugLog.Tag.RECORDER, "media focus request failed", "result=$result owner=$owner")
        }
    }

    @Synchronized
    fun release(owner: String) {
        if (!owners.remove(owner)) return
        if (owners.isNotEmpty()) return
        val request = focusRequest ?: return
        focusRequest = null
        runCatching { audioManager?.abandonAudioFocusRequest(request) }
        debugLog?.log(DebugLog.Tag.RECORDER, "media focus released", "owner=$owner")
    }

    @Synchronized
    fun releaseAll() {
        owners.clear()
        val request = focusRequest ?: return
        focusRequest = null
        runCatching { audioManager?.abandonAudioFocusRequest(request) }
        debugLog?.log(DebugLog.Tag.RECORDER, "media focus released", "reason=release_all")
    }
}
