package com.example.bro.bridge

import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.Uri
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.produceState
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.example.bro.ui.theme.JarvisCyan
import com.example.bro.ui.theme.JarvisTextPrimary
import com.example.bro.ui.theme.JarvisTextSecondary
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import java.util.concurrent.TimeUnit

data class CitationItem(val title: String, val url: String, val snippet: String = "")
data class ImagePreviewItem(val url: String, val caption: String = "")

private val previewHttpClient = OkHttpClient.Builder()
    .connectTimeout(4, TimeUnit.SECONDS)
    .readTimeout(8, TimeUnit.SECONDS)
    .build()

@Composable
fun CitationsStrip(
    citations: List<CitationItem>,
    images: List<ImagePreviewItem>,
    modifier: Modifier = Modifier
) {
    if (citations.isEmpty() && images.isEmpty()) return
    val context = LocalContext.current

    Column(modifier = modifier.fillMaxWidth()) {
        if (images.isNotEmpty()) {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .horizontalScroll(rememberScrollState()),
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                images.forEach { img ->
                    val bmp by produceState<Bitmap?>(initialValue = null, key1 = img.url) {
                        value = withContext(Dispatchers.IO) {
                            runCatching {
                                val req = Request.Builder().url(img.url).get().build()
                                previewHttpClient.newCall(req).execute().use { r ->
                                    if (!r.isSuccessful) null
                                    else r.body?.bytes()?.let { b -> BitmapFactory.decodeByteArray(b, 0, b.size) }
                                }
                            }.getOrNull()
                        }
                    }
                    Surface(
                        color = Color(0xFF0B1324),
                        shape = RoundedCornerShape(10.dp),
                        border = BorderStroke(0.5.dp, Color(0x4400E5FF)),
                        modifier = Modifier
                            .width(140.dp)
                            .clickable {
                                runCatching {
                                    context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(img.url)))
                                }
                            }
                    ) {
                        Column(modifier = Modifier.padding(6.dp)) {
                            if (bmp != null) {
                                Image(
                                    bitmap = bmp!!.asImageBitmap(),
                                    contentDescription = img.caption,
                                    contentScale = ContentScale.Crop,
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .height(82.dp)
                                        .clip(RoundedCornerShape(8.dp))
                                )
                            } else {
                                Spacer(
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .height(82.dp)
                                        .clip(RoundedCornerShape(8.dp))
                                        .background(Color(0xFF152038))
                                )
                            }
                            if (img.caption.isNotBlank()) {
                                Spacer(modifier = Modifier.height(4.dp))
                                Text(
                                    text = img.caption,
                                    color = JarvisTextSecondary,
                                    fontSize = 10.sp,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis
                                )
                            }
                        }
                    }
                }
            }
            Spacer(modifier = Modifier.height(6.dp))
        }

        if (citations.isNotEmpty()) {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .horizontalScroll(rememberScrollState()),
                horizontalArrangement = Arrangement.spacedBy(6.dp)
            ) {
                citations.forEachIndexed { idx, src ->
                    Surface(
                        color = Color(0xFF13203A),
                        shape = RoundedCornerShape(999.dp),
                        border = BorderStroke(0.5.dp, Color(0x5500E5FF)),
                        modifier = Modifier.clickable {
                            runCatching {
                                context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(src.url)))
                            }
                        }
                    ) {
                        val shortLabel = when {
                            src.title.isNotBlank() && !src.title.startsWith("http") -> src.title.take(28)
                            else -> runCatching { Uri.parse(src.url).host?.removePrefix("www.") }.getOrNull() ?: "source"
                        }
                        Text(
                            text = "[${idx + 1}] $shortLabel",
                            color = JarvisCyan,
                            fontSize = 10.sp,
                            fontWeight = FontWeight.Medium,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                            modifier = Modifier.padding(horizontal = 10.dp, vertical = 5.dp)
                        )
                    }
                }
            }
        }
    }
}
