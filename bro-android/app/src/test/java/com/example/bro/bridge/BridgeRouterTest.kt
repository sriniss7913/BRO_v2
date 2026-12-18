package com.example.bro.bridge

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class BridgeRouterTest {

    @Test
    fun bridgeModelsDefaultsAndSerialization() {
        val payload = ChatPayload(
            message = "Vanakkam",
            turnId = "t-123",
            sessionId = "s-1"
        )
        assertEquals("Vanakkam", payload.text)
        assertEquals("t-123", payload.requestId)
        assertEquals("phone_s24", payload.sourceAgent)

        val fallbackResult = RouteChatResult(
            ok = true,
            reply = "Answered via Pi",
            targetAgent = "pi_bro",
            fellBackToPi = true
        )
        assertTrue(fallbackResult.ok)
        assertTrue(fallbackResult.fellBackToPi)
        assertFalse(fallbackResult.authError)
    }

    @Test
    fun bridgeConfigConstantsMatchTailscaleEndpoints() {
        assertEquals("http://100.79.87.60:8768", BridgeConfig.DEFAULT_PI_URL)
        assertEquals("http://100.79.188.19:8766", BridgeConfig.DEFAULT_PC_URL)
        assertEquals("ta-IN", BridgeConfig.DEFAULT_LOCALE)
    }
}
