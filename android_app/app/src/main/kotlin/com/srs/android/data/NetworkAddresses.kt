package com.srs.android.data

/**
 * Validation and sanitizing for host-advertised addresses (the `addresses`
 * list returned by `/health`). Only safe IPv4 unicast literals are kept.
 */
object NetworkAddresses {
    /**
     * Keep only safe IPv4 literal aliases; drops loopback, link-local,
     * unspecified, multicast, reserved and the 172.16.0.0/12 virtual ranges.
     * Entries are trimmed, validated as strict dotted-quad IPv4 literals,
     * deduplicated preserving the first occurrence, and returned as the
     * trimmed original string.
     */
    fun sanitizeAliases(addresses: List<String>): List<String> {
        val kept = LinkedHashSet<String>()
        for (raw in addresses) {
            val trimmed = raw.trim()
            if (isSafeIpv4Literal(trimmed)) kept.add(trimmed)
        }
        return kept.toList()
    }

    private fun isSafeIpv4Literal(s: String): Boolean {
        val parts = s.split('.')
        if (parts.size != 4) return false
        val octets = IntArray(4) { i ->
            val part = parts[i]
            if (part.length !in 1..3) return false
            if (part.any { it !in '0'..'9' }) return false
            val value = part.toIntOrNull() ?: return false
            if (value !in 0..255) return false
            value
        }
        val a = octets[0]
        val b = octets[1]
        val c = octets[2]
        val d = octets[3]
        if (a == 0) return false                 // 0.0.0.0/8 unspecified
        if (a == 127) return false               // 127.0.0.0/8 loopback
        if (a == 169 && b == 254) return false   // 169.254.0.0/16 link-local
        if (a == 172 && b in 16..31) return false // 172.16.0.0/12 virtual ranges
        if (a >= 224) return false               // 224.0.0.0/4 multicast and reserved
        if (a == 255 && b == 255 && c == 255 && d == 255) return false
        return true
    }
}
