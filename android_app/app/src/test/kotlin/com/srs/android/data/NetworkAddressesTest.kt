package com.srs.android.data

import org.junit.Assert.assertEquals
import org.junit.Test

class NetworkAddressesTest {

    @Test
    fun `keeps safe unicast ipv4 literals`() {
        val input = listOf(
            "192.168.1.9",
            "10.0.0.5",
            "100.83.5.81",
            "8.8.8.8",
            "10.0.0.0",
        )
        assertEquals(input, NetworkAddresses.sanitizeAliases(input))
    }

    @Test
    fun `drops loopback link-local unspecified virtual multicast reserved and junk`() {
        val input = listOf(
            "127.0.0.1",
            "172.17.16.1",
            "172.16.0.1",
            "172.31.255.254",
            "169.254.1.1",
            "0.0.0.0",
            "224.0.0.1",
            "239.1.1.1",
            "255.255.255.255",
            "host.local",
            "192.168.1",
            "999.1.1.1",
            "",
        )
        assertEquals(emptyList<String>(), NetworkAddresses.sanitizeAliases(input))
    }

    @Test
    fun `trims and deduplicates preserving order`() {
        val input = listOf(
            " 192.168.1.9 ",
            "10.0.0.5",
            "192.168.1.9",
            "172.17.16.1",
            "10.0.0.5",
            "100.83.5.81",
        )
        assertEquals(
            listOf("192.168.1.9", "10.0.0.5", "100.83.5.81"),
            NetworkAddresses.sanitizeAliases(input),
        )
    }
}
