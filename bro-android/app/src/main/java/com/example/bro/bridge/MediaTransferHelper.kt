package com.example.bro.bridge

import android.Manifest
import android.content.ContentUris
import android.content.ContentValues
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import androidx.core.content.ContextCompat
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.io.File

data class LocalMediaFile(
    val filename: String,
    val bytes: ByteArray,
    val sizeKb: Int
)

object MediaTransferHelper {
    fun requiredImagePermission(): String =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            Manifest.permission.READ_MEDIA_IMAGES
        } else {
            Manifest.permission.READ_EXTERNAL_STORAGE
        }

    fun hasImagePermission(context: Context): Boolean =
        ContextCompat.checkSelfPermission(context, requiredImagePermission()) == PackageManager.PERMISSION_GRANTED

    suspend fun findLatestPhoto(context: Context, screenshotsOnly: Boolean = false): LocalMediaFile? =
        withContext(Dispatchers.IO) {
            val projection = arrayOf(
                MediaStore.Images.Media._ID,
                MediaStore.Images.Media.DISPLAY_NAME,
                MediaStore.Images.Media.RELATIVE_PATH,
                MediaStore.Images.Media.DATE_ADDED
            )
            val selection = if (screenshotsOnly) {
                "${MediaStore.Images.Media.RELATIVE_PATH} LIKE ? OR ${MediaStore.Images.Media.DISPLAY_NAME} LIKE ?"
            } else null
            val selectionArgs = if (screenshotsOnly) arrayOf("%Screenshot%", "%Screenshot%") else null
            val sortOrder = "${MediaStore.Images.Media.DATE_ADDED} DESC"

            context.contentResolver.query(
                MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
                projection,
                selection,
                selectionArgs,
                sortOrder
            )?.use { cursor ->
                if (!cursor.moveToFirst()) return@withContext null
                val idCol = cursor.getColumnIndexOrThrow(MediaStore.Images.Media._ID)
                val nameCol = cursor.getColumnIndexOrThrow(MediaStore.Images.Media.DISPLAY_NAME)
                val id = cursor.getLong(idCol)
                val name = cursor.getString(nameCol) ?: "photo_$id.jpg"
                val uri = ContentUris.withAppendedId(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, id)
                val bytes = context.contentResolver.openInputStream(uri)?.use { it.readBytes() }
                    ?: return@withContext null
                if (bytes.isEmpty()) return@withContext null
                LocalMediaFile(
                    filename = name,
                    bytes = bytes,
                    sizeKb = (bytes.size / 1024).coerceAtLeast(1)
                )
            }
        }

    data class SavedAttachment(
        val localPath: String,
        val filename: String,
        val mimeType: String,
        val savedLocation: String
    )

    suspend fun saveAttachmentToDevice(
        context: Context,
        filename: String,
        mimeType: String,
        bytes: ByteArray
    ): SavedAttachment = withContext(Dispatchers.IO) {
        val safeName = filename.replace(Regex("[^A-Za-z0-9._-]"), "_").ifBlank { "file.bin" }
        val cacheDir = File(context.filesDir, "bridge_attachments").apply { mkdirs() }
        val cacheFile = File(cacheDir, "${System.currentTimeMillis()}_$safeName")
        cacheFile.writeBytes(bytes)

        val isImage = mimeType.startsWith("image/")
        val savedLabel = runCatching {
            val resolver = context.contentResolver
            val collection = if (isImage) {
                MediaStore.Images.Media.EXTERNAL_CONTENT_URI
            } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                MediaStore.Downloads.EXTERNAL_CONTENT_URI
            } else {
                MediaStore.Files.getContentUri("external")
            }
            val values = ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, safeName)
                put(MediaStore.MediaColumns.MIME_TYPE, mimeType)
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    put(
                        MediaStore.MediaColumns.RELATIVE_PATH,
                        if (isImage) "${Environment.DIRECTORY_PICTURES}/BRO" else "${Environment.DIRECTORY_DOWNLOADS}/BRO"
                    )
                    put(MediaStore.MediaColumns.IS_PENDING, 1)
                }
            }
            val uri = resolver.insert(collection, values)
            if (uri != null) {
                resolver.openOutputStream(uri)?.use { it.write(bytes) }
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    values.clear()
                    values.put(MediaStore.MediaColumns.IS_PENDING, 0)
                    resolver.update(uri, values, null, null)
                }
                if (isImage) "Gallery (Pictures/BRO)" else "Downloads/BRO"
            } else {
                "App Cache"
            }
        }.getOrDefault("App Cache")

        SavedAttachment(
            localPath = cacheFile.absolutePath,
            filename = safeName,
            mimeType = mimeType,
            savedLocation = savedLabel
        )
    }
}
