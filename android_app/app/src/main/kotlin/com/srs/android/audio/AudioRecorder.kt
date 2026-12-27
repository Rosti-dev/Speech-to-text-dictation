package com.srs.android.audio

import android.content.Context
import android.media.AudioManager
import android.media.MediaRecorder
import android.os.Build
import com.srs.android.update.InstallGate
import java.io.File

/**
 * Wraps MediaRecorder to capture mono 16kHz OGG/Opus audio to a file.
 *
 * Why MediaRecorder (not AudioRecord + manual encode): we let the platform
 * do the heavy lifting (Opus encoding is hardware-accelerated on most devices)
 * which keeps CPU/battery low. The host decodes OGG, MP3, WAV, FLAC via
 * ffmpeg/torchaudio. We pick OGG/Opus because it's both encoded efficiently
 * and decoded correctly by the host.
 *
 * All modes produce one continuous durable file. Streaming/preview modes
 * upload disposable snapshots without splitting or restarting the recorder.
 */
interface RecordingSource {
    fun start(outFile: File)
    fun stop(): File?
    fun stopQuiet()
    fun snapshotTo(dest: File): Boolean
    fun isActive(): Boolean

    /**
     * Peak amplitude since the previous call (0..32767), or 0 when idle.
     * Used only for capture diagnostics: on a muted/blocked microphone this
     * stays at 0 for the whole recording (Opus then also drops to a very low
     * VBR bitrate, which is what the host observed as ~12.5 kbps uploads).
     */
    fun maxAmplitude(): Int

    /** Human-readable audio source for the current/last capture. */
    fun captureSource(): String = "unknown"
}

class AudioRecorder(private val app: Context) : RecordingSource {

    private var recorder: MediaRecorder? = null
    private var current: File? = null
    private var isPaused: Boolean = false
    @Volatile private var sourceName: String = "unknown"

    /** Start recording into [outFile]. Throws if RECORD_AUDIO is missing. */
    @Synchronized
    override fun start(outFile: File) {
        check(recorder == null) { "Another recording is already active" }
        // Atomic capture-vs-update-commit gate: the updater refuses to commit
        // while a capture is in flight, and this throws while a commit is
        // being started (the process is about to be replaced).
        InstallGate.captureStarting()
        try {
            outFile.parentFile?.mkdirs()
            if (outFile.exists()) outFile.delete()
            // A voice/VoIP call (Discord, WhatsApp, …) puts the device in
            // MODE_IN_COMMUNICATION. Use the ASR source instead of the call's
            // processed path; the OS may still silence us - see AudioSourceSelector.
            val mode = runCatching {
                app.getSystemService(AudioManager::class.java)?.mode
            }.getOrNull() ?: AudioManager.MODE_NORMAL
            val audioManager = runCatching {
                app.getSystemService(AudioManager::class.java)
            }.getOrNull()
            val source = AudioSourceSelector.sourceForMode(mode)
            // When the call owns a headset mic, request the built-in mic: the
            // framework's concurrency policy is per input device.
            val preferred = CallAudioRoute.preferredBuiltinMic(audioManager)
            val rec = try {
                createAndStart(source, outFile, preferred).also {
                    sourceName = AudioSourceSelector.label(source) +
                        if (preferred != null) "/builtin_mic" else ""
                }
            } catch (e: Exception) {
                // Some devices reject VOICE_RECOGNITION while a call is active.
                // MIC is no worse than not recording; the peak diagnostic still
                // reports whether it delivered silence.
                if (source == MediaRecorder.AudioSource.MIC) throw e
                createAndStart(MediaRecorder.AudioSource.MIC, outFile, preferred).also {
                    sourceName = "mic_fallback" + if (preferred != null) "/builtin_mic" else ""
                }
            }
            recorder = rec
            current = outFile
            isPaused = false
        } catch (t: Throwable) {
            InstallGate.captureStartFailed()
            throw t
        }
    }

    private fun createAndStart(
        source: Int,
        outFile: File,
        preferred: android.media.AudioDeviceInfo?,
    ): MediaRecorder {
        val rec = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            MediaRecorder(app)
        } else {
            @Suppress("DEPRECATION")
            MediaRecorder()
        }
        return try {
            rec.apply {
                setAudioSource(source)
                setOutputFormat(MediaRecorder.OutputFormat.OGG)
                setAudioEncoder(MediaRecorder.AudioEncoder.OPUS)
                setAudioEncodingBitRate(32_000)  // 32 kbps Opus - small + clear for speech
                setAudioSamplingRate(16_000)     // host expects 16 kHz anyway
                setAudioChannels(1)              // mono
                setOutputFile(outFile.absolutePath)
                if (preferred != null) setPreferredDevice(preferred)
                prepare()
                start()
            }
            rec
        } catch (e: Exception) {
            runCatching { rec.release() }
            runCatching { outFile.delete() }
            throw e
        }
    }

    fun pause() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
            recorder?.pause(); isPaused = true
        }
    }

    fun resume() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
            recorder?.resume(); isPaused = false
        }
    }

    /** Returns the file we just wrote to, or null if nothing was recorded. */
    @Synchronized
    override fun stop(): File? {
        val rec = recorder ?: return null
        return try {
            rec.stop()
            current
        } catch (e: RuntimeException) {
            // stop() throws when no audio was captured (e.g. mic permission
            // Keep even a partial file: a recorder error is not proof that all
            // captured audio is unusable. The durable queue exposes the error.
            current
        } finally {
            try { rec.release() } catch (_: Exception) {}
            recorder = null
            current = null
            isPaused = false
            InstallGate.captureStopped()
        }
    }

    /** Best-effort cleanup; safe to call multiple times. */
    override fun stopQuiet() {
        try { recorder?.let { stop() } } catch (_: Exception) {}
    }

    /** The file currently being recorded into, or null if not recording. */
    fun currentFile(): File? = current

    /**
     * Copy the live recording file into [dest] by reading it until EOF.
     *
     * MediaRecorder appends to a regular file while recording, so a plain
     * buffered copy is safe (a regular file always reaches EOF; no hang risk).
     * The host decodes a truncated OGG just fine, which is what makes periodic
     * snapshot uploads viable.
     *
     * @return true if a snapshot was written; false when not recording, there
     *   is no file, the file is still empty, or the copy failed.
     */
    override fun snapshotTo(dest: File): Boolean {
        val src = current ?: return false
        if (recorder == null) return false
        if (!src.exists() || src.length() == 0L) return false
        return try {
            dest.parentFile?.mkdirs()
            src.inputStream().use { input ->
                dest.outputStream().use { output ->
                    input.copyTo(output, bufferSize = 64 * 1024)
                    output.flush()
                }
            }
            true
        } catch (_: Exception) {
            false
        }
    }

    override fun isActive(): Boolean = recorder != null && !isPaused

    /** True while a started recording is paused (still owns the microphone). */
    fun isPaused(): Boolean = recorder != null && isPaused

    @Synchronized
    override fun maxAmplitude(): Int = try {
        recorder?.maxAmplitude ?: 0
    } catch (_: Exception) {
        0
    }

    override fun captureSource(): String = sourceName
}
