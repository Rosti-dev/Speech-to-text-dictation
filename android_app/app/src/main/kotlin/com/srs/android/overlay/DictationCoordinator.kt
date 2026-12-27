package com.srs.android.overlay

/**
 * Process-wide claim on the single microphone capture shared by the keyboard
 * and the floating mic bubble. The bubble and the keyboard stop each other's
 * recording instead of failing with "Another recording is already active".
 */
object DictationCoordinator {
    enum class Owner { IME, BUBBLE }

    @Volatile
    var activeOwner: Owner? = null
        private set

    private val lock = Any()

    /** Returns true only when the claim succeeded (nobody else owns the mic). */
    fun tryStart(owner: Owner): Boolean = synchronized(lock) {
        if (activeOwner != null) return false
        activeOwner = owner
        true
    }

    fun release(owner: Owner) {
        synchronized(lock) {
            if (activeOwner == owner) activeOwner = null
        }
    }

    fun ownerOf(): Owner? = activeOwner
}
