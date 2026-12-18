package com.example.bro.bridge

import com.jcraft.jsch.ChannelExec
import com.jcraft.jsch.JSch
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.io.ByteArrayOutputStream
import java.util.Properties

data class PiSshResult(
    val ok: Boolean,
    val exitCode: Int,
    val output: String,
    val error: String? = null
)

class PiSshClient(private val config: BridgeConfig) {

    suspend fun checkStatus(): PiSshResult =
        runCommand(
            "XDG_RUNTIME_DIR=/run/user/1000 systemctl --user is-active bro-pi.service; " +
                "tailscale ip -4 2>/dev/null || hostname -I"
        )

    suspend fun restartPiAgent(): PiSshResult =
        runCommand(
            "XDG_RUNTIME_DIR=/run/user/1000 systemctl --user restart bro-pi.service && " +
                "sleep 1 && " +
                "XDG_RUNTIME_DIR=/run/user/1000 systemctl --user is-active bro-pi.service"
        )

    suspend fun fetchLogs(lines: Int = 40): PiSshResult {
        val count = lines.coerceIn(10, 120)
        return runCommand(
            "XDG_RUNTIME_DIR=/run/user/1000 journalctl --user -u bro-pi.service -n $count --no-pager"
        )
    }

    suspend fun runCommand(command: String, port: Int = 22, timeoutMs: Int = 8000): PiSshResult =
        withContext(Dispatchers.IO) {
            val host = config.piSshHost
            val user = config.piSshUser
            val password = config.piSshPassword
            var session: com.jcraft.jsch.Session? = null
            var channel: ChannelExec? = null
            try {
                val jsch = JSch()
                session = jsch.getSession(user, host, port)
                session.setPassword(password)
                val cfg = Properties()
                cfg["StrictHostKeyChecking"] = "no"
                session.setConfig(cfg)
                session.connect(timeoutMs)

                channel = session.openChannel("exec") as ChannelExec
                channel.setCommand(command)
                val outBuf = ByteArrayOutputStream()
                val errBuf = ByteArrayOutputStream()
                channel.inputStream = null
                channel.setErrStream(errBuf)
                val stdoutStream = channel.inputStream
                channel.connect(timeoutMs)

                val buffer = ByteArray(1024)
                while (true) {
                    while (stdoutStream.available() > 0) {
                        val read = stdoutStream.read(buffer, 0, buffer.size)
                        if (read < 0) break
                        outBuf.write(buffer, 0, read)
                    }
                    if (channel.isClosed) {
                        if (stdoutStream.available() > 0) continue
                        break
                    }
                    Thread.sleep(60)
                }

                val exitCode = channel.exitStatus
                val stdout = outBuf.toString(Charsets.UTF_8.name()).trim()
                val stderr = errBuf.toString(Charsets.UTF_8.name()).trim()
                val combined = listOf(stdout, stderr).filter { it.isNotBlank() }.joinToString("\n")
                PiSshResult(
                    ok = exitCode == 0,
                    exitCode = exitCode,
                    output = combined.ifBlank { "(exit=$exitCode)" },
                    error = if (exitCode == 0) null else (stderr.ifBlank { "Exit $exitCode" })
                )
            } catch (e: Exception) {
                PiSshResult(
                    ok = false,
                    exitCode = -1,
                    output = "",
                    error = "${e.javaClass.simpleName}: ${e.message ?: "SSH failed"}"
                )
            } finally {
                runCatching { channel?.disconnect() }
                runCatching { session?.disconnect() }
            }
        }
}
