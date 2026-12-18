package com.example.bro.bridge

import com.google.gson.annotations.SerializedName

enum class BridgeRouteMode {
    ROUTE_PI,
    ROUTE_PC,
    ROUTE_MULTI
}

enum class NodeStatus {
    UNKNOWN,
    CHECKING,
    ONLINE,
    OFFLINE,
    AUTH_ERROR
}

data class BridgeMessageUi(
    val turnId: String,
    val role: String,
    val text: String,
    val sourceAgent: String,
    val targetAgent: String,
    val createdAtMs: Long,
    val syncedToPi: Boolean = false
)

data class ChatPayload(
    val message: String,
    val text: String = message,
    @SerializedName("turn_id") val turnId: String,
    @SerializedName("request_id") val requestId: String = turnId,
    @SerializedName("session_id") val sessionId: String,
    @SerializedName("source_agent") val sourceAgent: String = "phone_s24",
    @SerializedName("llm_provider") val llmProvider: String = "gemini",
    @SerializedName("attachment_ids") val attachmentIds: List<String> = emptyList()
)

data class AudioChatPayload(
    @SerializedName("audio_b64") val audioB64: String,
    @SerializedName("turn_id") val turnId: String,
    @SerializedName("request_id") val requestId: String = turnId,
    @SerializedName("session_id") val sessionId: String,
    @SerializedName("source_agent") val sourceAgent: String = "phone_s24",
    @SerializedName("llm_provider") val llmProvider: String = "gemini",
    val locale: String = "ta-IN"
)

data class ChatAttachmentDto(
    @SerializedName("file_id") val fileId: String = "",
    val filename: String = "",
    @SerializedName("mime_type") val mimeType: String = "application/octet-stream",
    @SerializedName("size_bytes") val sizeBytes: Long = 0L,
    @SerializedName("download_path") val downloadPath: String = ""
)

data class ChatReply(
    val ok: Boolean = true,
    val reply: String = "",
    val transcript: String? = null,
    val cancelled: Boolean = false,
    val error: String? = null,
    @SerializedName("turn_id") val turnId: String? = null,
    @SerializedName("target_agent") val targetAgent: String? = null,
    @SerializedName("estimated_inr") val estimatedInr: Double? = null,
    val attachments: List<ChatAttachmentDto> = emptyList(),
    val citations: List<CitationItem> = emptyList(),
    val images: List<ImagePreviewItem> = emptyList()
)

data class CancelPayload(
    @SerializedName("turn_id") val turnId: String,
    @SerializedName("request_id") val requestId: String = turnId,
    @SerializedName("session_id") val sessionId: String
)

data class TurnDto(
    @SerializedName("turn_id") val turnId: String,
    @SerializedName("session_id") val sessionId: String,
    @SerializedName("source_agent") val sourceAgent: String,
    @SerializedName("target_agent") val targetAgent: String,
    val role: String,
    val content: String,
    @SerializedName("created_at") val createdAt: String
)

data class SyncTurnsPayload(
    val turns: List<TurnDto>
)

data class ContextRecentResponse(
    val ok: Boolean = true,
    @SerializedName("session_id") val sessionId: String = "",
    val turns: List<TurnDto> = emptyList()
)

data class SyncStatePayload(
    val memories: List<Map<String, String>> = emptyList(),
    val usage: List<Map<String, Any>> = emptyList()
)

data class WakePcResponse(
    val ok: Boolean = false,
    val mac: String? = null,
    val dispatched: Boolean = false,
    val error: String? = null
)

data class RouteChatResult(
    val ok: Boolean,
    val reply: String,
    val targetAgent: String,
    val transcript: String? = null,
    val attachments: List<ChatAttachmentDto> = emptyList(),
    val citations: List<CitationItem> = emptyList(),
    val images: List<ImagePreviewItem> = emptyList(),
    val fellBackToPi: Boolean = false,
    val fellBackToPc: Boolean = false,
    val authError: Boolean = false,
    val cancelled: Boolean = false,
    val error: String? = null
)

object BridgeUiBus {
    val toggleControlsTick = kotlinx.coroutines.flow.MutableStateFlow(0)
    val openLogsTick = kotlinx.coroutines.flow.MutableStateFlow(0)
    val syncBrainTick = kotlinx.coroutines.flow.MutableStateFlow(0)
    val openDrawerTick = kotlinx.coroutines.flow.MutableStateFlow(0)
    val routeModeOverride = kotlinx.coroutines.flow.MutableStateFlow<BridgeRouteMode?>(null)
}
