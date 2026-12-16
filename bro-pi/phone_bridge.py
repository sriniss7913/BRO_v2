import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel
import uvicorn

from config import get_config
from pi_agent import BroPiAgent


class ChatRequest(BaseModel):
    message: str
    request_id: str | None = None


class CancelRequest(BaseModel):
    request_id: str


HTML_PAGE = """<!DOCTYPE html>
<html lang="ta">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Bro Live Bridge</title>
  <style>
    :root {
      --bg: #0e1116;
      --surface: #161b22;
      --surface-2: #1f2630;
      --border: #2d3643;
      --text: #e6edf3;
      --muted: #9aa6b2;
      --accent: #4da3ff;
      --danger: #f85149;
      --ok: #3fb950;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100dvh;
      background: var(--bg);
      color: var(--text);
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      display: flex;
      flex-direction: column;
    }
    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 14px 16px;
      border-bottom: 1px solid var(--border);
      background: rgba(14, 17, 22, 0.9);
      backdrop-filter: blur(8px);
      position: sticky;
      top: 0;
      z-index: 10;
    }
    .brand { display: flex; align-items: center; gap: 10px; font-weight: 600; }
    .dot {
      width: 9px; height: 9px; border-radius: 50%;
      background: var(--muted); transition: 0.2s;
    }
    .dot.listening { background: var(--danger); box-shadow: 0 0 10px var(--danger); }
    .dot.thinking { background: var(--accent); box-shadow: 0 0 10px var(--accent); }
    .dot.speaking { background: var(--ok); box-shadow: 0 0 10px var(--ok); }
    select {
      background: var(--surface-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px 10px;
      font-size: 13px;
    }
    main {
      flex: 1;
      width: 100%;
      max-width: 760px;
      margin: 0 auto;
      padding: 16px;
      display: flex;
      flex-direction: column;
      gap: 12px;
      overflow-y: auto;
    }
    .msg {
      padding: 12px 14px;
      border-radius: 14px;
      line-height: 1.5;
      white-space: pre-wrap;
      word-break: break-word;
      max-width: 88%;
    }
    .msg.user { align-self: flex-end; background: #1d3b5c; border: 1px solid #2f5d8c; }
    .msg.bro { align-self: flex-start; background: var(--surface); border: 1px solid var(--border); }
    .msg.meta { align-self: center; font-size: 12px; color: var(--muted); background: transparent; padding: 4px; }
    .live-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 10px 14px;
      font-size: 14px;
      min-height: 46px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
    }
    .interim { color: var(--muted); font-style: italic; }
    .composer {
      position: sticky;
      bottom: 0;
      background: var(--bg);
      border-top: 1px solid var(--border);
      padding: 10px 14px calc(12px + env(safe-area-inset-bottom));
    }
    .composer-inner {
      max-width: 760px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .input-row {
      display: flex;
      align-items: flex-end;
      gap: 8px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 18px;
      padding: 8px 10px;
    }
    textarea {
      flex: 1;
      background: transparent;
      border: 0;
      color: var(--text);
      font-size: 16px;
      line-height: 1.4;
      resize: none;
      max-height: 140px;
      min-height: 24px;
      outline: none;
      font-family: inherit;
    }
    .controls { display: flex; gap: 8px; justify-content: space-between; align-items: center; }
    .left-controls, .right-controls { display: flex; gap: 8px; align-items: center; }
    button {
      border: 1px solid var(--border);
      background: var(--surface-2);
      color: var(--text);
      border-radius: 999px;
      padding: 9px 14px;
      font-size: 14px;
      font-weight: 500;
      cursor: pointer;
    }
    button.primary { background: var(--accent); color: #08111d; border-color: transparent; font-weight: 600; }
    button.danger { background: rgba(248, 81, 73, 0.16); border-color: var(--danger); color: #ff9b96; }
    button.active-mic { background: var(--danger); color: #fff; border-color: transparent; }
    button:disabled { opacity: 0.45; cursor: not-allowed; }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <span id="statusDot" class="dot"></span>
      <span>Bro Live</span>
      <span id="statusText" style="font-size:12px;color:var(--muted);font-weight:400;">Idle</span>
    </div>
    <select id="langSelect" aria-label="Language">
      <option value="ta-IN" selected>தமிழ் (ta-IN)</option>
      <option value="en-IN">English (en-IN)</option>
    </select>
  </header>

  <main id="chatLog">
    <div class="msg meta">Mic for live transcription, Send to ask Bro, Cancel to stop.</div>
  </main>

  <div class="composer">
    <div class="composer-inner">
      <div class="live-card">
        <div>
          <span id="finalTranscript"></span>
          <span id="interimTranscript" class="interim"></span>
          <span id="placeholderHint" class="interim">Live transcript appears here...</span>
        </div>
        <button id="replayBtn" onclick="speakLast()" disabled>TTS</button>
      </div>

      <div class="input-row">
        <textarea id="inputBox" rows="1" placeholder="Type or use keyboard voice typing..."></textarea>
      </div>

      <div class="controls">
        <div class="left-controls">
          <button id="micBtn" onclick="toggleMic()">Mic</button>
          <button id="cancelBtn" class="danger" onclick="cancelAll()" disabled>Cancel</button>
        </div>
        <div class="right-controls">
          <button id="sendBtn" class="primary" onclick="sendMessage()">Send</button>
        </div>
      </div>
    </div>
  </div>

  <script>
    const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
    let recognition = null;
    let isListening = false;
    let activeController = null;
    let activeRequestId = null;
    let lastReply = "";
    let finalBuffer = "";

    const chatLog = document.getElementById("chatLog");
    const inputBox = document.getElementById("inputBox");
    const finalEl = document.getElementById("finalTranscript");
    const interimEl = document.getElementById("interimTranscript");
    const hintEl = document.getElementById("placeholderHint");
    const micBtn = document.getElementById("micBtn");
    const cancelBtn = document.getElementById("cancelBtn");
    const sendBtn = document.getElementById("sendBtn");
    const replayBtn = document.getElementById("replayBtn");
    const statusDot = document.getElementById("statusDot");
    const statusText = document.getElementById("statusText");
    const langSelect = document.getElementById("langSelect");

    function setStatus(mode, label) {
      statusDot.className = "dot" + (mode ? " " + mode : "");
      statusText.textContent = label;
    }

    function appendMsg(role, text) {
      const div = document.createElement("div");
      div.className = "msg " + role;
      div.textContent = text;
      chatLog.appendChild(div);
      chatLog.scrollTop = chatLog.scrollHeight;
      return div;
    }

    function refreshTranscriptHint() {
      const hasText = Boolean(finalEl.textContent || interimEl.textContent);
      hintEl.style.display = hasText ? "none" : "inline";
    }

    function stopSpeechSynthesis() {
      if ("speechSynthesis" in window) {
        window.speechSynthesis.cancel();
      }
    }

    function speakText(text) {
      if (!text || !("speechSynthesis" in window)) return;
      stopSpeechSynthesis();
      const utter = new SpeechSynthesisUtterance(text);
      utter.lang = langSelect.value;
      utter.onstart = () => setStatus("speaking", "Speaking");
      utter.onend = () => {
        if (!activeController && !isListening) setStatus("", "Idle");
        syncButtons();
      };
      utter.onerror = () => {
        if (!activeController && !isListening) setStatus("", "Idle");
        syncButtons();
      };
      window.speechSynthesis.speak(utter);
    }

    function speakLast() {
      if (lastReply) speakText(lastReply);
    }

    function syncButtons() {
      const busy = Boolean(activeController);
      const speaking = "speechSynthesis" in window && window.speechSynthesis.speaking;
      micBtn.classList.toggle("active-mic", isListening);
      micBtn.textContent = isListening ? "Stop Mic" : "Mic";
      cancelBtn.disabled = !(busy || isListening || speaking);
      sendBtn.disabled = busy;
      replayBtn.disabled = !lastReply;
    }

    function initRecognition() {
      if (!SpeechRec) return null;
      const rec = new SpeechRec();
      rec.continuous = true;
      rec.interimResults = true;
      rec.lang = langSelect.value;

      rec.onresult = (event) => {
        let interim = "";
        let finals = "";
        for (let i = event.resultIndex; i < event.results.length; i++) {
          const transcript = event.results[i][0].transcript;
          if (event.results[i].isFinal) {
            finals += transcript + " ";
          } else {
            interim += transcript;
          }
        }
        if (finals) {
          finalBuffer = (finalBuffer + " " + finals).trim();
          finalEl.textContent = finalBuffer;
          inputBox.value = finalBuffer;
          autoResize();
        }
        interimEl.textContent = interim;
        refreshTranscriptHint();
      };

      rec.onerror = (e) => {
        if (e.error !== "aborted") appendMsg("meta", "Mic error: " + e.error);
        isListening = false;
        setStatus("", "Idle");
        syncButtons();
      };

      rec.onend = () => {
        isListening = false;
        interimEl.textContent = "";
        refreshTranscriptHint();
        if (!activeController) setStatus("", "Idle");
        syncButtons();
      };
      return rec;
    }

    function toggleMic() {
      if (!SpeechRec) {
        appendMsg("meta", "Live Web Speech not supported in this browser; use keyboard voice typing.");
        return;
      }
      if (isListening) {
        recognition?.stop();
        isListening = false;
        syncButtons();
        return;
      }
      stopSpeechSynthesis();
      finalBuffer = inputBox.value.trim();
      finalEl.textContent = finalBuffer;
      interimEl.textContent = "";
      refreshTranscriptHint();

      recognition = initRecognition();
      isListening = true;
      setStatus("listening", "Listening");
      syncButtons();
      recognition.start();
    }

    async function cancelAll() {
      if (isListening && recognition) {
        recognition.abort();
        isListening = false;
      }
      stopSpeechSynthesis();

      if (activeController) {
        const reqId = activeRequestId;
        activeController.abort();
        activeController = null;
        activeRequestId = null;
        if (reqId) {
          fetch("/chat/cancel", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ request_id: reqId })
          }).catch(() => {});
        }
        appendMsg("meta", "Cancelled.");
      }

      interimEl.textContent = "";
      refreshTranscriptHint();
      setStatus("", "Idle");
      syncButtons();
    }

    async function sendMessage() {
      const text = (inputBox.value || finalBuffer).trim();
      if (!text || activeController) return;

      if (isListening && recognition) {
        recognition.stop();
        isListening = false;
      }
      stopSpeechSynthesis();

      appendMsg("user", text);
      inputBox.value = "";
      finalBuffer = "";
      finalEl.textContent = "";
      interimEl.textContent = "";
      refreshTranscriptHint();
      autoResize();

      const reqId = crypto.randomUUID ? crypto.randomUUID() : String(Date.now());
      const controller = new AbortController();
      activeController = controller;
      activeRequestId = reqId;
      setStatus("thinking", "Thinking");
      syncButtons();

      const thinkingBubble = appendMsg("bro", "...");

      try {
        const res = await fetch("/chat", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          signal: controller.signal,
          body: JSON.stringify({ message: text, request_id: reqId })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || data.error || ("HTTP " + res.status));

        lastReply = data.reply || "";
        thinkingBubble.textContent = lastReply || "(empty response)";
        setStatus("", "Idle");
        speakText(lastReply);
      } catch (err) {
        if (err.name === "AbortError") {
          thinkingBubble.textContent = "[Cancelled]";
        } else {
          thinkingBubble.textContent = "Error: " + err.message;
        }
        setStatus("", "Idle");
      } finally {
        activeController = null;
        activeRequestId = null;
        syncButtons();
      }
    }

    function autoResize() {
      inputBox.style.height = "auto";
      inputBox.style.height = Math.min(inputBox.scrollHeight, 140) + "px";
    }

    inputBox.addEventListener("input", autoResize);
    inputBox.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendMessage();
      }
    });
    refreshTranscriptHint();
    syncButtons();
  </script>
</body>
</html>
"""


from config import get_config
from pi_agent import create_app


app = create_app(get_config(), html_page=HTML_PAGE)


if __name__ == "__main__":
    cfg = get_config()
    uvicorn.run(app, host=cfg.pi_host, port=cfg.phone_bridge_port)
