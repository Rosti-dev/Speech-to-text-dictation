package com.srs.android.audio

import android.content.Context
import android.media.AudioAttributes
import android.media.MediaPlayer
import com.srs.android.data.CallAudioStore
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import java.io.File

/**
 * Tiny sequential player for retained call audio (OGG/Opus segments).
 * One call plays at a time; segments play in order and the player releases
 * its MediaPlayer when the last one completes or the screen goes away.
 */
object CallAudioPlayer {

    data class State(
        val callId: String? = null,
        val playing: Boolean = false,
        val error: Boolean = false,
    )

    private val _state = MutableStateFlow(State())
    val state = _state.asStateFlow()

    private var player: MediaPlayer? = null
    private var queue: List<File> = emptyList()
    private var index = 0
    private var currentCallId: String? = null

    /** Start [callId] audio, or stop it when the same call is already active. */
    fun toggle(context: Context, callId: String, audioPaths: List<String>) {
        if (currentCallId == callId) {
            stop()
            return
        }
        stopInternal()
        val files = CallAudioStore(context.filesDir)
            .existing(*audioPaths.toTypedArray())
        if (files.isEmpty()) {
            _state.value = State(callId = callId, playing = false, error = true)
            return
        }
        queue = files
        index = 0
        currentCallId = callId
        _state.value = State(callId = callId, playing = true)
        playCurrent(context)
    }

    fun stop() {
        stopInternal()
    }

    /** Consume a shown playback error so it does not re-toast on re-entry. */
    fun clearError() {
        if (_state.value.error) _state.value = State()
    }

    private fun playCurrent(context: Context) {
        val file = queue.getOrNull(index)
        if (file == null) {
            stopInternal()
            return
        }
        try {
            val mp = MediaPlayer()
            player = mp
            // Explicitly play on the media stream so call audio is audible
            // even after call-mode audio routing has been active.
            mp.setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build()
            )
            mp.setDataSource(file.absolutePath)
            mp.setOnCompletionListener {
                if (currentCallId == null) return@setOnCompletionListener
                runCatching { mp.release() }
                if (player === mp) player = null
                index++
                if (index < queue.size) {
                    playCurrent(context)
                } else {
                    stopInternal()
                }
            }
            mp.setOnErrorListener { _, _, _ ->
                stopInternal(error = true)
                true
            }
            mp.prepare()
            mp.start()
        } catch (e: Exception) {
            stopInternal(error = true)
        }
    }

    private fun stopInternal(error: Boolean = false) {
        val failedCall = if (error) currentCallId else null
        runCatching { player?.stop() }
        runCatching { player?.release() }
        player = null
        queue = emptyList()
        index = 0
        currentCallId = null
        _state.value = State(callId = failedCall, playing = false, error = error)
    }
}
