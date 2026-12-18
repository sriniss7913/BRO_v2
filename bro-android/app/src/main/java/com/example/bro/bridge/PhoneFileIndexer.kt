package com.example.bro.bridge

import android.content.Context
import android.os.Environment
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.Calendar
import java.util.concurrent.TimeUnit

/**
 * Crawls Galaxy S24 storage buckets (`downloads`, `whatsapp`, `documents`, `media`)
 * and returns file metadata entries for `tonypi` `file_index`.
 */
object PhoneFileIndexer {
    private val textExts = setOf("txt", "md", "py", "csv", "json", "log", "yaml", "yml")

    fun scan(scope: String = "full", bucket: String = ""): JSONArray {
        val extRoot = Environment.getExternalStorageDirectory()
        val isBucketScan = scope.equals("bucket", ignoreCase = true)
        val whatsappDirs = mutableListOf(
            File(extRoot, "WhatsApp/Media"),
            File(extRoot, "Android/media/com.whatsapp/WhatsApp/Media")
        )
        if (!isBucketScan) {
            // Nightly full crawl also indexes local WhatsApp Backups & Databases metadata
            whatsappDirs.addAll(
                listOf(
                    File(extRoot, "WhatsApp/Backups"),
                    File(extRoot, "Android/media/com.whatsapp/WhatsApp/Backups"),
                    File(extRoot, "WhatsApp/Databases"),
                    File(extRoot, "Android/media/com.whatsapp/WhatsApp/Databases")
                )
            )
        }
        val buckets: Map<String, List<File>> = mapOf(
            "downloads" to listOf(File(extRoot, "Download")),
            "whatsapp" to whatsappDirs,
            "documents" to listOf(File(extRoot, "Documents")),
            "media" to listOf(File(extRoot, "DCIM"))
        )

        val bktKey = bucket.trim().lowercase()
        val selected = if (isBucketScan && bktKey in buckets) {
            mapOf(bktKey to buckets.getValue(bktKey))
        } else {
            buckets
        }

        val isFastWhatsappBucket = isBucketScan && bktKey == "whatsapp"
        val cap = if (isFastWhatsappBucket) 500 else 1500
        val collected = ArrayList<JSONObject>(if (isFastWhatsappBucket) 512 else 1500)
        for ((bkt, dirs) in selected) {
            for (dir in dirs) {
                if (!dir.exists() || !dir.isDirectory) continue
                walkDir(
                    dir = dir,
                    bucket = bkt,
                    collected = collected,
                    skipSentAndBackups = isFastWhatsappBucket,
                    maxCollect = if (isFastWhatsappBucket) 2500 else cap
                )
                if (!isFastWhatsappBucket && collected.size >= cap) break
            }
            if (!isFastWhatsappBucket && collected.size >= cap) break
        }
        val finalItems = if (isFastWhatsappBucket && collected.size > cap) {
            collected.sortedByDescending { it.optDouble("modified_epoch", 0.0) }.take(cap)
        } else if (collected.size > cap) {
            collected.take(cap)
        } else {
            collected
        }
        val out = JSONArray()
        for (obj in finalItems) out.put(obj)
        return out
    }

    private fun walkDir(
        dir: File,
        bucket: String,
        collected: MutableList<JSONObject>,
        skipSentAndBackups: Boolean,
        maxCollect: Int
    ) {
        val children = runCatching { dir.listFiles() }.getOrNull() ?: return
        for (f in children) {
            if (collected.size >= maxCollect) return
            val name = f.name
            if (name.startsWith(".") || name.equals(".Statuses", ignoreCase = true)) continue
            if (f.isDirectory) {
                if (skipSentAndBackups && (name.equals("Sent", ignoreCase = true) || name.equals("Backups", ignoreCase = true))) {
                    continue
                }
                walkDir(f, bucket, collected, skipSentAndBackups, maxCollect)
            } else if (f.isFile) {
                val ext = f.extension.lowercase()
                val snip = if (ext in textExts && f.length() <= 2 * 1024 * 1024L) {
                    runCatching { f.bufferedReader().use { r ->
                        val buf = CharArray(200)
                        val n = r.read(buf, 0, 200)
                        if (n > 0) String(buf, 0, n) else ""
                    } }.getOrDefault("")
                } else ""
                collected.add(JSONObject().apply {
                    put("bucket", bucket)
                    put("full_path", f.absolutePath)
                    put("filename", name)
                    put("ext", ext)
                    put("size_bytes", f.length())
                    put("modified_epoch", f.lastModified() / 1000.0)
                    put("snippet", snip)
                })
            }
        }
    }

    class DailyFileIndexWorker(appContext: Context, params: WorkerParameters) : CoroutineWorker(appContext, params) {
        override suspend fun doWork(): Result {
            val files = scan("full", "")
            val holder = PiHubWsClientHolder.get(applicationContext)
            holder.sendScanFilesResult("daily-auto", files)
            return Result.success()
        }
    }

    fun scheduleDailyIndex(context: Context) {
        runCatching {
            val now = Calendar.getInstance()
            val next = Calendar.getInstance().apply {
                set(Calendar.HOUR_OF_DAY, 2)
                set(Calendar.MINUTE, 30)
                set(Calendar.SECOND, 0)
                if (before(now)) add(Calendar.DAY_OF_YEAR, 1)
            }
            val initialDelayMs = (next.timeInMillis - now.timeInMillis).coerceAtLeast(60_000L)
            val req = PeriodicWorkRequestBuilder<DailyFileIndexWorker>(24, TimeUnit.HOURS)
                .setInitialDelay(initialDelayMs, TimeUnit.MILLISECONDS)
                .build()
            WorkManager.getInstance(context.applicationContext).enqueueUniquePeriodicWork(
                "bro_daily_file_index",
                ExistingPeriodicWorkPolicy.KEEP,
                req
            )
        }
    }
}
