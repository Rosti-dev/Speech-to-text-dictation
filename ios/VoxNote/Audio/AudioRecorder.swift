import AVFoundation
import Foundation

/// Records mono 16 kHz AAC (m4a).
///
/// Why not OGG/Opus like Android: AVFoundation cannot write OGG. The host
/// decodes by content (libsndfile first, then ffmpeg), and it already accepts
/// m4a, so the format difference costs nothing on the wire and keeps the
/// client on the platform's own encoder.
final class AudioRecorder {
    enum RecorderError: LocalizedError {
        case sessionDenied(String)
        case cannotRecord(String)

        var errorDescription: String? {
            switch self {
            case .sessionDenied(let message): return message
            case .cannotRecord(let message): return message
            }
        }
    }

    private var recorder: AVAudioRecorder?
    private(set) var outputURL: URL?

    /// When true (default) the recording session interrupts other audio apps
    /// so music and podcasts pause while recording. When false, `.mixWithOthers`
    /// keeps them playing.
    var pauseMedia: Bool = true

    var isRecording: Bool { recorder?.isRecording == true }
    var isPaused: Bool { recorder?.isPaused == true }

    /// Peak level of the last call, 0...1.
    func currentLevel() -> Float {
        guard let recorder else { return 0 }
        recorder.updateMeters()
        let power = recorder.averagePower(forChannel: 0)
        // -60 dB is "very quiet"; map that to 0 and 0 dB to 1.
        let normalized = (power + 60) / 60
        return max(0, min(1, normalized))
    }

    /// Prepare the audio session. Must be called before recording.
    func activateSession() throws {
        let session = AVAudioSession.sharedInstance()
        do {
            var options: AVAudioSession.CategoryOptions = [.allowBluetooth]
            if pauseMedia {
                // No mix option: activating the session pauses other audio.
                options.insert(.defaultToSpeaker)
            } else {
                // Explicitly mix with other audio instead of interrupting it.
                options.insert(.mixWithOthers)
            }
            try session.setCategory(
                .playAndRecord,
                mode: .default,
                options: options
            )
            try session.setActive(true)
        } catch {
            throw RecorderError.sessionDenied(error.localizedDescription)
        }
    }

    func deactivateSession() {
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    /// Start recording into [url]. The file is created by the recorder.
    func start(url: URL) throws {
        stop()
        try activateSession()

        let settings: [String: Any] = [
            AVFormatIDKey: Int(kAudioFormatMPEG4AAC),
            AVSampleRateKey: 16_000.0,
            AVNumberOfChannelsKey: 1,
            AVEncoderBitRateKey: 32_000,
            AVEncoderAudioQualityKey: AVAudioQuality.high.rawValue
        ]
        do {
            let newRecorder = try AVAudioRecorder(url: url, settings: settings)
            newRecorder.isMeteringEnabled = true
            guard newRecorder.record() else {
                throw RecorderError.cannotRecord("The recorder refused to start")
            }
            recorder = newRecorder
            outputURL = url
        } catch let error as RecorderError {
            throw error
        } catch {
            throw RecorderError.cannotRecord(error.localizedDescription)
        }
    }

    func pause() {
        recorder?.pause()
    }

    func resume() {
        guard let recorder, recorder.isPaused else { return }
        recorder.record()
    }

    /// Stop and return the finished file.
    @discardableResult
    func stop() -> URL? {
        guard let recorder else { return nil }
        let url = outputURL
        recorder.stop()
        self.recorder = nil
        outputURL = nil
        deactivateSession()
        return url
    }

    /// Stop without finalizing (used when the recording is thrown away).
    func stopQuietly() {
        _ = stop()
    }
}
