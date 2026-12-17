package com.srs.android.audio

import android.media.AudioManager
import android.media.MediaRecorder

/**
 * Chooses the microphone source for one recording.
 *
 * Android's concurrent-capture policy gives an active voice/VoIP call priority;
 * a second ordinary app may be started but receive silence. An app cannot
 * override that policy (it needs a privileged permission or accessibility
 * service). What the app *can* do is avoid the call's communication processing
 * path: `VOICE_COMMUNICATION` applies the call's AGC/AEC, while
 * `VOICE_RECOGNITION` is the ASR-oriented source and has the best chance of
 * delivering the raw microphone signal during a call. Outside a call the
 * proven `MIC` source is kept.
 */
object AudioSourceSelector {

    /** Source to request for the given [AudioManager.getMode] value. */
    fun sourceForMode(mode: Int): Int = when (mode) {
        AudioManager.MODE_IN_CALL,
        AudioManager.MODE_IN_COMMUNICATION,
        -> MediaRecorder.AudioSource.VOICE_RECOGNITION
        else -> MediaRecorder.AudioSource.MIC
    }

    /** Short, log-safe name for diagnostics. */
    fun label(source: Int): String = when (source) {
        MediaRecorder.AudioSource.VOICE_RECOGNITION -> "voice_recognition"
        MediaRecorder.AudioSource.VOICE_COMMUNICATION -> "voice_communication"
        MediaRecorder.AudioSource.MIC -> "mic"
        MediaRecorder.AudioSource.UNPROCESSED -> "unprocessed"
        else -> "source_$source"
    }

    /** True when the device is in a voice/VoIP call mode. */
    fun isCallMode(mode: Int): Boolean =
        mode == AudioManager.MODE_IN_CALL || mode == AudioManager.MODE_IN_COMMUNICATION
}
