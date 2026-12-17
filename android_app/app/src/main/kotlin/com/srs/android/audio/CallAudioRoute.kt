package com.srs.android.audio

import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.Build

/**
 * Route helpers for capturing during a call.
 *
 * Android's concurrent-capture policy is applied per input device. If the call
 * uses an external headset microphone, the phone's built-in mic is a different
 * device and can be requested explicitly with
 * `MediaRecorder.setPreferredDevice()`. If the call uses the built-in mic
 * (speaker/earpiece), there is no second device and the framework may silence
 * this app - nothing in an ordinary app can override that.
 */
object CallAudioRoute {

    /** Headset-style devices that are likely to own the call microphone. */
    fun isExternalDeviceType(type: Int): Boolean = when (type) {
        AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
        AudioDeviceInfo.TYPE_BLE_HEADSET,
        AudioDeviceInfo.TYPE_WIRED_HEADSET,
        AudioDeviceInfo.TYPE_USB_HEADSET,
        AudioDeviceInfo.TYPE_USB_DEVICE,
        -> true
        else -> false
    }

    /**
     * The built-in mic when (and only when) the call is routed to an external
     * headset. Returns null when no separation is possible.
     */
    fun preferredBuiltinMic(am: AudioManager?): AudioDeviceInfo? {
        if (am == null || !AudioSourceSelector.isCallMode(am.mode)) return null
        val communication = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            runCatching { am.communicationDevice }.getOrNull()
        } else null
        val external = if (communication != null) {
            isExternalDeviceType(communication.type)
        } else {
            runCatching {
                @Suppress("DEPRECATION")
                am.isBluetoothScoOn || am.isWiredHeadsetOn
            }.getOrDefault(false)
        }
        if (!external) return null
        return runCatching {
            am.getDevices(AudioManager.GET_DEVICES_INPUTS)
                .firstOrNull { it.type == AudioDeviceInfo.TYPE_BUILTIN_MIC }
        }.getOrNull()
    }

    /** Current call route, for diagnostics. */
    fun communicationLabel(am: AudioManager?): String {
        if (am == null) return "unknown"
        val device = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            runCatching { am.communicationDevice }.getOrNull()
        } else null
        return if (device != null) typeLabel(device.type) else "legacy"
    }

    /** Comma-separated input device types, for diagnostics. */
    fun inputTypes(am: AudioManager?): String = runCatching {
        am?.getDevices(AudioManager.GET_DEVICES_INPUTS)
            ?.map { typeLabel(it.type) }
            ?.distinct()
            ?.joinToString(",")
            ?: "unknown"
    }.getOrDefault("unknown")

    fun typeLabel(type: Int): String = when (type) {
        AudioDeviceInfo.TYPE_BUILTIN_MIC -> "builtin_mic"
        AudioDeviceInfo.TYPE_BUILTIN_SPEAKER -> "builtin_speaker"
        AudioDeviceInfo.TYPE_BLUETOOTH_SCO -> "bluetooth_sco"
        AudioDeviceInfo.TYPE_BLE_HEADSET -> "ble_headset"
        AudioDeviceInfo.TYPE_WIRED_HEADSET -> "wired_headset"
        AudioDeviceInfo.TYPE_USB_HEADSET -> "usb_headset"
        AudioDeviceInfo.TYPE_USB_DEVICE -> "usb_device"
        AudioDeviceInfo.TYPE_TELEPHONY -> "telephony"
        else -> "type_$type"
    }
}
