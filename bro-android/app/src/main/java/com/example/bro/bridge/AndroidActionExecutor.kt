package com.example.bro.bridge

import java.util.UUID

data class ActionExecutionResult(
    val ok: Boolean,
    val summary: String
)

/**
 * Phase-2 boundary for local Android device actions (AccessibilityService / Intents).
 * Remote Pi/PC replies are strictly display + TTS only; actions execute ONLY upon
 * explicit local user confirmation on the phone and log as role="tool" turns.
 */
interface AndroidActionExecutor {
    suspend fun executeLocalAction(
        goal: String,
        confirmedByUser: Boolean,
        sessionId: String
    ): ActionExecutionResult
}

class Phase1ConfirmOnlyExecutor(
    private val syncRepository: TurnSyncRepository
) : AndroidActionExecutor {

    override suspend fun executeLocalAction(
        goal: String,
        confirmedByUser: Boolean,
        sessionId: String
    ): ActionExecutionResult {
        if (!confirmedByUser) {
            return ActionExecutionResult(
                ok = false,
                summary = "Phone action blocked: explicit local user confirmation required."
            )
        }
        // Phase-2 hook: delegate to TaskPipelineExecutor / BroAccessibilityService here.
        val summary = "Phase-2 phone action queued for '$goal'."
        syncRepository.recordTurn(
            turnId = UUID.randomUUID().toString(),
            sessionId = sessionId,
            sourceAgent = "phone_s24",
            targetAgent = "phone_s24",
            role = "tool",
            text = summary,
            syncedToPi = 0
        )
        return ActionExecutionResult(ok = true, summary = summary)
    }
}
