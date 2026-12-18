package com.example.bro.bridge

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.graphics.BitmapFactory
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectTransformGestures
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import androidx.core.content.FileProvider
import kotlinx.coroutines.launch
import java.io.File

private fun formatFileSize(bytes: Long): String {
    if (bytes <= 0L) return ""
    return when {
        bytes < 1024L -> "$bytes B"
        bytes < 1024L * 1024L -> "${(bytes / 1024L).coerceAtLeast(1)} KB"
        else -> String.format("%.1f MB", bytes / (1024.0 * 1024.0))
    }
}

private fun isTextPreviewable(fileName: String, mimeType: String): Boolean {
    if (mimeType.startsWith("text/")) return true
    val ext = fileName.substringAfterLast('.', "").lowercase()
    return ext in setOf("py", "kt", "kts", "java", "js", "ts", "json", "md", "txt", "log", "yaml", "yml", "csv", "xml", "sh", "sql", "ini", "cfg")
}

private fun openExternally(context: Context, file: File, mimeType: String, onError: (String) -> Unit) {
    runCatching {
        val uri = FileProvider.getUriForFile(context, "${context.packageName}.fileprovider", file)
        val intent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, mimeType.ifBlank { "*/*" })
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        context.startActivity(Intent.createChooser(intent, "Open ${file.name}").addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
    }.onFailure {
        onError("No app found to open ${file.name}")
    }
}

private fun shareFile(context: Context, file: File, mimeType: String, onError: (String) -> Unit) {
    runCatching {
        val uri = FileProvider.getUriForFile(context, "${context.packageName}.fileprovider", file)
        val intent = Intent(Intent.ACTION_SEND).apply {
            type = mimeType.ifBlank { "*/*" }
            putExtra(Intent.EXTRA_STREAM, uri)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        context.startActivity(Intent.createChooser(intent, "Share ${file.name}").addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
    }.onFailure {
        onError("Share failed: ${it.message}")
    }
}

@Composable
fun ChatFileAttachmentCard(
    filePath: String,
    fileName: String,
    mimeType: String,
    savedLocation: String,
    onStatusMessage: (String) -> Unit = {}
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val file = remember(filePath) { File(filePath) }
    val exists = remember(filePath) { file.exists() }
    val fileSize = remember(filePath) { if (exists) formatFileSize(file.length()) else "" }
    val isImage = mimeType.startsWith("image/") ||
        fileName.substringAfterLast('.', "").lowercase() in setOf("png", "jpg", "jpeg", "webp", "gif")

    var showImageViewer by remember { mutableStateOf(false) }
    var textPreviewContent by remember { mutableStateOf<String?>(null) }

    val openAction: () -> Unit = {
        if (!exists) {
            onStatusMessage("File no longer on disk: $fileName")
        } else if (isImage) {
            showImageViewer = true
        } else if (isTextPreviewable(fileName, mimeType) && file.length() <= 512_000L) {
            textPreviewContent = runCatching { file.readText(Charsets.UTF_8) }
                .getOrElse { "Unable to read file: ${it.message}" }
        } else {
            openExternally(context, file, mimeType, onStatusMessage)
        }
    }

    val saveAction: () -> Unit = {
        if (!exists) {
            onStatusMessage("File missing: $fileName")
        } else {
            scope.launch {
                val saved = MediaTransferHelper.saveAttachmentToDevice(
                    context = context,
                    filename = fileName,
                    mimeType = mimeType.ifBlank { "application/octet-stream" },
                    bytes = file.readBytes()
                )
                onStatusMessage("Saved ${saved.filename} to ${saved.savedLocation}")
            }
        }
    }

    val shareAction: () -> Unit = {
        if (!exists) {
            onStatusMessage("File missing: $fileName")
        } else {
            shareFile(context, file, mimeType, onStatusMessage)
        }
    }

    Surface(
        shape = RoundedCornerShape(14.dp),
        color = Color(0xFF1A2334),
        border = BorderStroke(1.dp, Color(0x444B8BF5)),
        modifier = Modifier.fillMaxWidth()
    ) {
        Column(modifier = Modifier.padding(10.dp)) {
            if (isImage) {
                val bmp = remember(filePath) {
                    runCatching {
                        if (exists) BitmapFactory.decodeFile(file.absolutePath) else null
                    }.getOrNull()
                }
                if (bmp != null) {
                    Box(
                        modifier = Modifier
                            .fillMaxWidth()
                            .clip(RoundedCornerShape(12.dp))
                            .clickable { showImageViewer = true }
                    ) {
                        Image(
                            bitmap = bmp.asImageBitmap(),
                            contentDescription = fileName,
                            contentScale = ContentScale.Crop,
                            modifier = Modifier
                                .fillMaxWidth()
                                .heightIn(min = 120.dp, max = 230.dp)
                        )
                        Surface(
                            color = Color(0xAA0B1020),
                            shape = RoundedCornerShape(8.dp),
                            modifier = Modifier
                                .align(Alignment.BottomEnd)
                                .padding(8.dp)
                        ) {
                            Text(
                                text = "Tap to view",
                                color = Color.White,
                                fontSize = 10.sp,
                                modifier = Modifier.padding(horizontal = 8.dp, vertical = 4.dp)
                            )
                        }
                    }
                    Spacer(modifier = Modifier.height(8.dp))
                }
            }

            Row(
                verticalAlignment = Alignment.CenterVertically,
                modifier = Modifier
                    .fillMaxWidth()
                    .clickable { openAction() }
            ) {
                val extBadge = fileName.substringAfterLast('.', "FILE").uppercase().take(4)
                Surface(
                    shape = RoundedCornerShape(8.dp),
                    color = if (isImage) Color(0xFF1E3A5F) else Color(0xFF233554),
                    modifier = Modifier.size(38.dp)
                ) {
                    Box(contentAlignment = Alignment.Center) {
                        Text(
                            text = if (isImage) "IMG" else extBadge,
                            color = Color(0xFF7DD3FC),
                            fontSize = 10.sp,
                            fontWeight = FontWeight.Bold,
                            fontFamily = FontFamily.Monospace
                        )
                    }
                }
                Spacer(modifier = Modifier.width(10.dp))
                Column(modifier = Modifier.weight(1f)) {
                    Text(
                        text = fileName,
                        color = Color(0xFFE8EEF8),
                        fontSize = 13.sp,
                        fontWeight = FontWeight.SemiBold,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                    Text(
                        text = listOfNotNull(
                            fileSize.takeIf { it.isNotBlank() },
                            savedLocation.takeIf { it.isNotBlank() }
                        ).joinToString(" • "),
                        color = Color(0xFF94A3B8),
                        fontSize = 11.sp,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                }
            }

            Spacer(modifier = Modifier.height(8.dp))
            Row(
                horizontalArrangement = Arrangement.spacedBy(8.dp),
                modifier = Modifier.fillMaxWidth()
            ) {
                AttachmentActionButton(label = "View", onClick = openAction, modifier = Modifier.weight(1f))
                AttachmentActionButton(label = "Save", onClick = saveAction, modifier = Modifier.weight(1f))
                AttachmentActionButton(label = "Share", onClick = shareAction, modifier = Modifier.weight(1f))
            }
        }
    }

    if (showImageViewer) {
        val bmp = remember(filePath) {
            runCatching { if (exists) BitmapFactory.decodeFile(file.absolutePath) else null }.getOrNull()
        }
        if (bmp != null) {
            FullScreenImageViewerDialog(
                title = fileName,
                bitmap = bmp,
                onSave = saveAction,
                onShare = shareAction,
                onDismiss = { showImageViewer = false }
            )
        }
    }

    if (textPreviewContent != null) {
        TextFilePreviewDialog(
            title = fileName,
            content = textPreviewContent.orEmpty(),
            onCopy = {
                val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                cm.setPrimaryClip(ClipData.newPlainText(fileName, textPreviewContent.orEmpty()))
                onStatusMessage("Copied $fileName")
            },
            onOpenExternal = { openExternally(context, file, mimeType, onStatusMessage) },
            onDismiss = { textPreviewContent = null }
        )
    }
}

@Composable
private fun AttachmentActionButton(
    label: String,
    onClick: () -> Unit,
    modifier: Modifier = Modifier
) {
    OutlinedButton(
        onClick = onClick,
        modifier = modifier.height(32.dp),
        contentPadding = PaddingValues(horizontal = 8.dp, vertical = 0.dp),
        shape = RoundedCornerShape(10.dp),
        border = BorderStroke(1.dp, Color(0x447DD3FC)),
        colors = ButtonDefaults.outlinedButtonColors(
            containerColor = Color(0xFF131B2B),
            contentColor = Color(0xFF93C5FD)
        )
    ) {
        Text(text = label, fontSize = 11.sp, fontWeight = FontWeight.Medium)
    }
}

@Composable
private fun FullScreenImageViewerDialog(
    title: String,
    bitmap: android.graphics.Bitmap,
    onSave: () -> Unit,
    onShare: () -> Unit,
    onDismiss: () -> Unit
) {
    var scale by remember { mutableFloatStateOf(1f) }
    Dialog(
        onDismissRequest = onDismiss,
        properties = DialogProperties(usePlatformDefaultWidth = false)
    ) {
        Surface(
            color = Color(0xF5060912),
            modifier = Modifier.fillMaxSize()
        ) {
            Column(modifier = Modifier.fillMaxSize()) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 12.dp, vertical = 10.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween
                ) {
                    Text(
                        text = title,
                        color = Color.White,
                        fontSize = 14.sp,
                        fontWeight = FontWeight.SemiBold,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                        modifier = Modifier.weight(1f)
                    )
                    Row {
                        TextButton(onClick = onSave) { Text("Save", color = Color(0xFF7DD3FC)) }
                        TextButton(onClick = onShare) { Text("Share", color = Color(0xFF7DD3FC)) }
                        TextButton(onClick = onDismiss) { Text("Close", color = Color(0xFFFCA5A5)) }
                    }
                }
                Box(
                    contentAlignment = Alignment.Center,
                    modifier = Modifier
                        .weight(1f)
                        .fillMaxWidth()
                        .pointerInput(Unit) {
                            detectTransformGestures { _, _, zoom, _ ->
                                scale = (scale * zoom).coerceIn(1f, 4f)
                            }
                        }
                ) {
                    Image(
                        bitmap = bitmap.asImageBitmap(),
                        contentDescription = title,
                        contentScale = ContentScale.Fit,
                        modifier = Modifier
                            .fillMaxSize()
                            .graphicsLayer(scaleX = scale, scaleY = scale)
                    )
                }
            }
        }
    }
}

@Composable
private fun TextFilePreviewDialog(
    title: String,
    content: String,
    onCopy: () -> Unit,
    onOpenExternal: () -> Unit,
    onDismiss: () -> Unit
) {
    Dialog(
        onDismissRequest = onDismiss,
        properties = DialogProperties(usePlatformDefaultWidth = false)
    ) {
        Surface(
            color = Color(0xFF0E1422),
            shape = RoundedCornerShape(16.dp),
            border = BorderStroke(1.dp, Color(0x444B8BF5)),
            modifier = Modifier
                .fillMaxSize()
                .padding(14.dp)
        ) {
            Column(modifier = Modifier.fillMaxSize().padding(12.dp)) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween
                ) {
                    Text(
                        text = title,
                        color = Color.White,
                        fontSize = 14.sp,
                        fontWeight = FontWeight.SemiBold,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                        modifier = Modifier.weight(1f)
                    )
                    Row {
                        TextButton(onClick = onCopy) { Text("Copy", color = Color(0xFF7DD3FC), fontSize = 12.sp) }
                        TextButton(onClick = onOpenExternal) { Text("Open", color = Color(0xFF7DD3FC), fontSize = 12.sp) }
                        TextButton(onClick = onDismiss) { Text("Close", color = Color(0xFFFCA5A5), fontSize = 12.sp) }
                    }
                }
                Spacer(modifier = Modifier.height(8.dp))
                Box(
                    modifier = Modifier
                        .weight(1f)
                        .fillMaxWidth()
                        .background(Color(0xFF070B14), RoundedCornerShape(10.dp))
                        .padding(10.dp)
                        .verticalScroll(rememberScrollState())
                        .horizontalScroll(rememberScrollState())
                ) {
                    Text(
                        text = content,
                        color = Color(0xFFD6E2F5),
                        fontSize = 12.sp,
                        fontFamily = FontFamily.Monospace
                    )
                }
            }
        }
    }
}
