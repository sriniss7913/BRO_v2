"""PC Lifecycle State Machine, Grounded Web Search, and Shared File Dropzone."""

from __future__ import annotations

import asyncio
import re
import hashlib
import logging
import uuid
from enum import Enum
from pathlib import Path
from typing import Any, Callable

import httpx

from bro_state import BroStateDB
from config import PiConfig
from ws_hub import ConnectionManager

logger = logging.getLogger(__name__)


class PCState(str, Enum):
    ASLEEP = "ASLEEP"
    WAKING = "WAKING"
    READY = "READY"
    BUSY = "BUSY"
    SLEEPING = "SLEEPING"


class PCLifecycleManager:
    """State machine (`ASLEEP -> WAKING -> READY -> BUSY -> SLEEPING`) for Windows PC jobs."""

    def __init__(
        self,
        config: PiConfig,
        db: BroStateDB,
        ws_hub: ConnectionManager,
        wol_sender: Callable[[str], dict[str, Any]],
    ) -> None:
        self.config = config
        self.db = db
        self.ws_hub = ws_hub
        self.wol_sender = wol_sender
        self.state: PCState = PCState.ASLEEP
        self._wake_lock = asyncio.Lock()

    async def probe_health(self) -> bool:
        url = self.config.pc_agent_url
        if not url:
            return False
        try:
            async with httpx.AsyncClient(timeout=self.config.pc_health_timeout_sec) as client:
                r = await client.get(f"{url}/health")
            if r.status_code == 200:
                if self.state in (PCState.ASLEEP, PCState.WAKING, PCState.SLEEPING):
                    self.state = PCState.READY
                return True
        except Exception:
            pass
        if self.state not in (PCState.WAKING, PCState.BUSY):
            self.state = PCState.ASLEEP
        return False

    async def ensure_ready(self, session_id: str, job_id: str) -> bool:
        if await self.probe_health():
            return True
        # Manual PC power policy: never send Wake-on-LAN automatically
        await self.ws_hub.emit_step("phone", session_id, job_id, "failed", "Windows PC Offline", "PC is offline (manual power-on only)")
        return False

    async def dispatch_job(self, command: str, session_id: str = "default") -> dict[str, Any]:
        job_id = f"pc-{uuid.uuid4().hex[:10]}"
        self.db.create_job(job_id, session_id, "pc", command, status="queued")
        await self.ws_hub.emit_step("phone", session_id, job_id, "queued", "Queued PC job", command[:120])

        ready = await self.ensure_ready(session_id, job_id)
        if not ready:
            self.db.update_job(job_id, "failed", error="PC did not wake within timeout")
            await self.ws_hub.emit_step("phone", session_id, job_id, "failed", "PC Wake Timeout", "Windows PC is still asleep or unreachable")
            return {"ok": False, "job_id": job_id, "pc_state": self.state.value, "error": "PC did not wake within timeout"}

        self.state = PCState.BUSY
        self.db.update_job(job_id, "running")
        await self.ws_hub.emit_step("phone", session_id, job_id, "running", "Running on Windows PC", command[:120])
        headers = {"Authorization": f"Bearer {self.config.pc_agent_token}"} if self.config.pc_agent_token else {}
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=5.0)) as client:
                resp = await client.post(
                    f"{self.config.pc_agent_url}/chat",
                    headers=headers,
                    json={"message": command, "turn_id": job_id, "session_id": session_id, "source_agent": "pi_bro"},
                )
            if resp.status_code == 200:
                data = resp.json()
                self.db.update_job(job_id, "completed", result=data)
                await self.ws_hub.emit_step("phone", session_id, job_id, "completed", "PC job completed", str(data.get("reply", ""))[:160])
                return {"ok": True, "job_id": job_id, "pc_state": PCState.READY.value, "result": data}
            err = f"HTTP {resp.status_code}: {resp.text[:300]}"
            self.db.update_job(job_id, "failed", error=err)
            return {"ok": False, "job_id": job_id, "pc_state": PCState.READY.value, "error": err}
        except Exception as exc:
            self.db.update_job(job_id, "failed", error=str(exc))
            return {"ok": False, "job_id": job_id, "pc_state": self.state.value, "error": str(exc)}
        finally:
            if self.state == PCState.BUSY:
                self.state = PCState.READY


def save_to_dropzone(
    files_dir: Path,
    db: BroStateDB,
    filename: str,
    raw: bytes,
    mime_type: str = "application/octet-stream",
    source_device: str = "phone",
) -> dict[str, Any]:
    files_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(filename or "upload.bin").name or "upload.bin"
    file_id = uuid.uuid4().hex[:12]
    dest = files_dir / f"{file_id}_{safe_name}"
    dest.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    meta = db.register_file(
        file_id=file_id,
        filename=safe_name,
        mime_type=mime_type or "application/octet-stream",
        size_bytes=len(raw),
        storage_path=str(dest),
        source_device=source_device,
        sha256=sha,
    )
    meta["download_url"] = f"/files/{file_id}"
    return meta



_VISUAL_QUERY_RE = re.compile(
    r"\b(image|images|photo|photos|picture|pictures|show|look like|telescope|galaxy|space|planet|rocket|news|latest|discovery|who is|what is|map|diagram|car|phone|animal|bird|building|place)\b",
    re.IGNORECASE,
)
_BAD_IMG_RE = re.compile(r"(\.svg|\.gif|\.ico|1x1|pixel|spacer|tracking|favicon|sprite|badge|button)", re.IGNORECASE)

def _derive_image_query(query: str, citations: list[dict[str, str]]) -> str:
    q = re.sub(
        r"^(search\s+(the\s+)?web\s+for|look\s+up|find\s+out\s+about|tell\s+me\s+about|latest\s+news\s+(on|about))\s+",
        "",
        (query or "").strip(),
        flags=re.IGNORECASE,
    ).strip(" ?!.")
    if len(q) >= 4:
        return q[:80]
    for c in citations or []:
        t = (c.get("title") or "").strip()
        if t and not t.startswith("http"):
            return t[:80]
    return (query or "")[:80]

def _fallback_image_search(
    query: str,
    citations: list[dict[str, str]] | None = None,
    timeout_s: float = 4.0,
    limit: int = 4,
) -> list[dict[str, str]]:
    """Bounded image-search fallback returning [{url, caption, source_url}] without API keys."""
    import json as _json
    import urllib.parse as _parse
    import urllib.request as _req

    search_q = _derive_image_query(query, citations or [])
    if not search_q:
        return []

    images: list[dict[str, str]] = []
    seen: set[str] = set()
    fallback_src = (citations[0].get("url", "") if citations else "")

    def _add(url: str, caption: str, source_url: str, mime: str = "", w: int = 0, h: int = 0) -> None:
        if len(images) >= limit or not url or not url.startswith("http"):
            return
        base_u = url.split("?")[0].lower()
        if _BAD_IMG_RE.search(base_u):
            return
        if mime and mime.lower() not in ("image/jpeg", "image/jpg", "image/png", "image/webp"):
            return
        if not mime and not any(base_u.endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp")):
            return
        if (w and w < 64) or (h and h < 64):
            return
        if base_u in seen:
            return
        seen.add(base_u)
        clean_cap = re.sub(r"^File:", "", (caption or "").strip())
        clean_cap = re.sub(r"\.[a-zA-Z0-9]{2,5}$", "", clean_cap).replace("_", " ").strip()
        images.append(
            {
                "url": url,
                "caption": clean_cap[:100] or search_q[:60],
                "source_url": source_url or fallback_src,
            }
        )

    # 1. Wikimedia Commons API (no key required)
    try:
        wm_url = (
            "https://commons.wikimedia.org/w/api.php?action=query&generator=search"
            f"&gsrnamespace=6&gsrsearch={_parse.quote(search_q)}&gsrlimit=8"
            "&prop=imageinfo&iiprop=url|mime|size&iiurlwidth=640&format=json"
        )
        r_wm = _req.Request(wm_url, headers={"User-Agent": "BRO-Pi/1.0"})
        with _req.urlopen(r_wm, timeout=timeout_s) as resp:
            data = _json.loads(resp.read().decode("utf-8", errors="ignore"))
        pages = list((data.get("query") or {}).get("pages", {}).values())
        pages.sort(key=lambda x: x.get("index", 999))
        for page in pages:
            infos = page.get("imageinfo") or []
            if not infos:
                continue
            info = infos[0]
            img_url = str(info.get("thumburl") or info.get("url") or "")
            _add(
                url=img_url,
                caption=str(page.get("title") or ""),
                source_url=str(info.get("descriptionurl") or fallback_src),
                mime=str(info.get("mime") or ""),
                w=int(info.get("thumbwidth") or info.get("width") or 0),
                h=int(info.get("thumbheight") or info.get("height") or 0),
            )
            if len(images) >= limit:
                break
    except Exception:
        pass

    # 2. Openverse fallback only if Wikimedia yielded zero items
    if not images:
        try:
            ov_url = f"https://api.openverse.org/v1/images/?q={_parse.quote(search_q)}&page_size=6"
            r_ov = _req.Request(ov_url, headers={"User-Agent": "BRO-Pi/1.0"})
            with _req.urlopen(r_ov, timeout=min(2.5, timeout_s)) as resp:
                data = _json.loads(resp.read().decode("utf-8", errors="ignore"))
                for item in data.get("results") or []:
                    _add(
                        url=str(item.get("thumbnail") or item.get("url") or ""),
                        caption=str(item.get("title") or ""),
                        source_url=str(item.get("foreign_landing_url") or item.get("url") or fallback_src),
                    )
                    if len(images) >= limit:
                        break
        except Exception:
            pass

    return images


def grounded_web_search(query: str, client: Any, model: str = "gemini-3.5-flash-lite") -> dict[str, Any]:
    """Perform grounded web search returning `{answer, citations: [{title, url, snippet}], images: [{url, caption}]}`."""
    if client is None:
        return {"ok": False, "answer": "Gemini client not configured.", "citations": [], "images": []}
    try:
        from google.genai import types

        resp = client.models.generate_content(
            model=model,
            contents=query,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.2,
            ),
        )
        answer = (resp.text or "").strip()
        citations: list[dict[str, str]] = []
        cands = getattr(resp, "candidates", None) or []
        if cands:
            gm = getattr(cands[0], "grounding_metadata", None)
            chunks = getattr(gm, "grounding_chunks", None) or []
            for ch in chunks[:6]:
                web = getattr(ch, "web", None)
                if web and getattr(web, "uri", None):
                    citations.append(
                        {
                            "title": str(getattr(web, "title", "") or web.uri),
                            "url": str(web.uri),
                            "snippet": "",
                        }
                    )
        images: list[dict[str, str]] = []
        if citations or _VISUAL_QUERY_RE.search(query or ""):
            images = _fallback_image_search(query, citations=citations, timeout_s=4.0, limit=4)
        return {"ok": True, "answer": answer, "citations": citations, "images": images}
    except Exception as exc:
        return {"ok": False, "answer": f"Web search error: {exc}", "citations": [], "images": []}
