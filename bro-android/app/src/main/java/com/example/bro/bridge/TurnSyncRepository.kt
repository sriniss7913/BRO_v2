package com.example.bro.bridge

import com.google.gson.Gson
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.time.Instant
import java.util.concurrent.TimeUnit

class TurnSyncRepository(
    private val turnDao: TurnDao,
    private val config: BridgeConfig,
    private val client: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(3, TimeUnit.SECONDS)
        .readTimeout(10, TimeUnit.SECONDS)
        .build(),
    private val gson: Gson = Gson()
) {
    private val jsonMedia = "application/json; charset=utf-8".toMediaType()

    suspend fun recordTurn(
        turnId: String,
        sessionId: String,
        sourceAgent: String,
        targetAgent: String,
        role: String,
        text: String,
        syncedToPi: Int = 0
    ): TurnEntity {
        val entity = TurnEntity(
            turnId = turnId,
            sessionId = sessionId,
            sourceAgent = sourceAgent,
            targetAgent = targetAgent,
            role = role,
            text = text,
            createdAtMs = System.currentTimeMillis(),
            syncedToPi = syncedToPi
        )
        turnDao.insertIgnore(entity)
        return entity
    }

    suspend fun loadLocalTurns(sessionId: String, limit: Int = 40): List<TurnEntity> =
        turnDao.getRecentTurns(sessionId, limit)

    suspend fun flushPendingTurns(sessionId: String): Int = withContext(Dispatchers.IO) {
        val pending = turnDao.getUnsyncedTurns()
        if (pending.isEmpty()) return@withContext 0
        val token = config.pcAgentToken
        if (token.isBlank()) return@withContext 0

        val dtos = pending.map {
            TurnDto(
                turnId = it.turnId,
                sessionId = it.sessionId,
                sourceAgent = it.sourceAgent,
                targetAgent = it.targetAgent,
                role = it.role,
                content = it.text,
                createdAt = Instant.ofEpochMilli(it.createdAtMs).toString()
            )
        }
        val body = gson.toJson(SyncTurnsPayload(dtos)).toRequestBody(jsonMedia)
        val req = Request.Builder()
            .url("${config.piUrl}/sync/turns")
            .header("Authorization", "Bearer $token")
            .post(body)
            .build()

        return@withContext try {
            client.newCall(req).execute().use { resp ->
                if (resp.isSuccessful) {
                    turnDao.markSynced(pending.map { it.turnId })
                    turnDao.pruneSyncedTurns(sessionId, keepCount = 200)
                    pending.size
                } else {
                    0
                }
            }
        } catch (_: Exception) {
            0
        }
    }

    suspend fun fetchRecentContext(sessionId: String, limit: Int = 20): List<TurnEntity> =
        withContext(Dispatchers.IO) {
            val token = config.pcAgentToken
            if (token.isBlank()) return@withContext turnDao.getRecentTurns(sessionId, limit)

            val req = Request.Builder()
                .url("${config.piUrl}/context/recent?session_id=$sessionId&limit=$limit")
                .header("Authorization", "Bearer $token")
                .get()
                .build()
            try {
                client.newCall(req).execute().use { resp ->
                    if (resp.isSuccessful) {
                        val parsed = gson.fromJson(resp.body?.string().orEmpty(), ContextRecentResponse::class.java)
                        val entities = parsed?.turns.orEmpty().mapIndexed { idx, dto ->
                            val rawTs = dto.createdAt.trim()
                            val parsedMs = runCatching { Instant.parse(rawTs).toEpochMilli() }
                                .recoverCatching {
                                    // Handle SQLite CURRENT_TIMESTAMP "YYYY-MM-DD HH:MM:SS" (UTC)
                                    val iso = rawTs.replace(' ', 'T') + if (rawTs.endsWith("Z")) "" else "Z"
                                    Instant.parse(iso).toEpochMilli()
                                }
                                .getOrDefault(idx.toLong())
                            TurnEntity(
                                turnId = dto.turnId,
                                sessionId = dto.sessionId.ifBlank { sessionId },
                                sourceAgent = dto.sourceAgent,
                                targetAgent = dto.targetAgent,
                                role = dto.role,
                                text = dto.content,
                                createdAtMs = parsedMs,
                                syncedToPi = 1
                            )
                        }
                        if (entities.isNotEmpty()) {
                            turnDao.insertAllIgnore(entities)
                        }
                    }
                }
            } catch (_: Exception) {
                // Offline fallback to local Room cache
            }
            turnDao.getRecentTurns(sessionId, limit)
        }

    suspend fun syncMemoryAndState(key: String, value: String, category: String = "fact"): Boolean =
        withContext(Dispatchers.IO) {
            val token = config.pcAgentToken
            if (token.isBlank()) return@withContext false
            val payload = SyncStatePayload(
                memories = listOf(
                    mapOf(
                        "key" to key,
                        "value" to value,
                        "category" to category,
                        "source_agent" to "phone_s24",
                        "updated_at" to Instant.now().toString()
                    )
                )
            )
            val req = Request.Builder()
                .url("${config.piUrl}/sync/state")
                .header("Authorization", "Bearer $token")
                .post(gson.toJson(payload).toRequestBody(jsonMedia))
                .build()
            try {
                client.newCall(req).execute().use { it.isSuccessful }
            } catch (_: Exception) {
                false
            }
        }
}
