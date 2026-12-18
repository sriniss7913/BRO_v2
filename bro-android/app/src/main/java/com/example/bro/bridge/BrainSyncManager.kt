package com.example.bro.bridge

import android.content.Context
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.io.File
import java.security.MessageDigest
import java.util.concurrent.TimeUnit

/**
 * Zero-Rebuild Runtime Brain Sync:
 * Stores `user.md`, `system_phone.md`, and `skills` markdown files inside `context.filesDir/brain/`
 * and syncs only files whose SHA-256 hash changed on `tonypi` (`GET /brain/manifest`).
 */
class BrainSyncManager(
    private val context: Context,
    private val config: BridgeConfig,
    private val client: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(15, TimeUnit.SECONDS)
        .build()
) {
    private val brainDir = File(context.filesDir, "brain").apply { mkdirs() }
    private val _brainVersion = MutableStateFlow("")
    val brainVersion: StateFlow<String> = _brainVersion.asStateFlow()

    private val _cachedFiles = MutableStateFlow<Map<String, String>>(loadFromDisk())
    val cachedFiles: StateFlow<Map<String, String>> = _cachedFiles.asStateFlow()

    private fun loadFromDisk(): Map<String, String> {
        val out = linkedMapOf<String, String>()
        if (!brainDir.exists()) return out
        brainDir.walkTopDown().filter { it.isFile && it.extension == "md" }.forEach { f ->
            val rel = f.relativeTo(brainDir).path.replace('\\', '/')
            runCatching { out[rel] = f.readText() }
        }
        return out
    }

    private fun sha256Hex(text: String): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(text.toByteArray(Charsets.UTF_8))
        return digest.joinToString("") { "%02x".format(it) }
    }

    fun getPrompt(relPath: String, fallback: String = ""): String =
        _cachedFiles.value[relPath] ?: fallback

    fun getUserProfile(): String = getPrompt("user.md", "")

    fun getPhoneSystemPrompt(): String = getPrompt("system_phone.md", "")

    fun getStateSnapshot(): String {
        val f = File(brainDir, "state_snapshot.json")
        return runCatching { if (f.exists()) f.readText() else "" }.getOrDefault("")
    }

    fun getSkills(): Map<String, String> =
        _cachedFiles.value.filterKeys { it.startsWith("skills/") }

    suspend fun syncFromPi(): Int = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank()) return@withContext 0

        // Prefer /brain/sync-bundle (includes user.md, skills/*.md, and state_snapshot.json)
        val bundleReq = Request.Builder()
            .url("$baseUrl/brain/sync-bundle")
            .header("Authorization", "Bearer $token")
            .get()
            .build()
        val bundleJson = runCatching {
            client.newCall(bundleReq).execute().use { resp ->
                if (!resp.isSuccessful) null else JSONObject(resp.body?.string().orEmpty())
            }
        }.getOrNull()

        if (bundleJson != null && bundleJson.optBoolean("ok", false)) {
            var count = 0
            val filesObj = bundleJson.optJSONObject("files")
            if (filesObj != null) {
                val keys = filesObj.keys()
                while (keys.hasNext()) {
                    val relPath = keys.next()
                    val meta = filesObj.optJSONObject(relPath) ?: continue
                    val content = meta.optString("content", "")
                    if (content.isNotEmpty()) {
                        val localFile = File(brainDir, relPath)
                        val remoteSha = meta.optString("sha256", "")
                        val localSha = if (localFile.exists()) sha256Hex(localFile.readText()) else ""
                        if (remoteSha.isBlank() || remoteSha != localSha) {
                            localFile.parentFile?.mkdirs()
                            localFile.writeText(content)
                            count++
                        }
                    }
                }
            }
            val snap = bundleJson.optJSONObject("state_snapshot")
            if (snap != null) {
                File(brainDir, "state_snapshot.json").writeText(snap.toString(2))
                count++
            }
            _brainVersion.value = bundleJson.optString("version", "")
            _cachedFiles.value = loadFromDisk()
            return@withContext count
        }

        val req = Request.Builder()
            .url("$baseUrl/brain/manifest")
            .header("Authorization", "Bearer $token")
            .get()
            .build()

        val manifestJson = runCatching {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return@withContext 0
                JSONObject(resp.body?.string().orEmpty())
            }
        }.getOrNull() ?: return@withContext 0

        val filesObj = manifestJson.optJSONObject("files") ?: return@withContext 0
        var updatedCount = 0
        val keys = filesObj.keys()
        while (keys.hasNext()) {
            val relPath = keys.next()
            val meta = filesObj.optJSONObject(relPath) ?: continue
            val remoteSha = meta.optString("sha256", "")
            val localFile = File(brainDir, relPath)
            val localSha = if (localFile.exists()) sha256Hex(localFile.readText()) else ""
            if (remoteSha.isNotBlank() && remoteSha == localSha) continue

            val fileReq = Request.Builder()
                .url("$baseUrl/brain/file/$relPath")
                .header("Authorization", "Bearer $token")
                .get()
                .build()
            runCatching {
                client.newCall(fileReq).execute().use { fResp ->
                    if (fResp.isSuccessful) {
                        val content = JSONObject(fResp.body?.string().orEmpty()).optString("content", "")
                        if (content.isNotEmpty()) {
                            localFile.parentFile?.mkdirs()
                            localFile.writeText(content)
                            updatedCount++
                        }
                    }
                }
            }
        }
        _brainVersion.value = manifestJson.optString("version", "")
        _cachedFiles.value = loadFromDisk()
        updatedCount
    }

    class BrainSyncWorker(appContext: Context, params: WorkerParameters) : CoroutineWorker(appContext, params) {
        override suspend fun doWork(): Result {
            val cfg = BridgeConfig(applicationContext)
            BrainSyncManager(applicationContext, cfg).syncFromPi()
            return Result.success()
        }
    }

    companion object {
        fun schedulePeriodicSync(context: Context) {
            runCatching {
                val req = PeriodicWorkRequestBuilder<BrainSyncWorker>(30, TimeUnit.MINUTES).build()
                WorkManager.getInstance(context.applicationContext).enqueueUniquePeriodicWork(
                    "bro_brain_sync_30m",
                    ExistingPeriodicWorkPolicy.KEEP,
                    req
                )
            }
        }
    }
}
