"""Artifact upload/download bridge between Windows PC and `tonypi` (`/files/upload`, `/files/{file_id}`)."""

from __future__ import annotations

import base64
import mimetypes
from pathlib import Path
from typing import Any

import httpx


class PiFileBridge:
    """Uploads generated artifacts to `tonypi`'s 24/7 dropzone and downloads inputs by `file_id`."""

    def __init__(self, pi_url: str, token: str) -> None:
        self.pi_url = pi_url.rstrip("/")
        self.token = token

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    async def upload_artifact(self, file_path: Path, action: str = "save") -> dict[str, Any]:
        p = Path(file_path).expanduser().resolve()
        if not p.exists() or not p.is_file():
            return {"ok": False, "error": f"File not found: {p}"}
        if not self.pi_url or not self.token:
            return {"ok": False, "error": "PI_AGENT_URL or PC_WORKER_TOKEN not configured"}
        raw = p.read_bytes()
        mime, _ = mimetypes.guess_type(p.name)
        payload = {
            "filename": p.name,
            "content_b64": base64.b64encode(raw).decode("ascii"),
            "action": action,
            "mime_type": mime or "application/octet-stream",
            "source_device": "pc",
        }
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                r = await client.post(f"{self.pi_url}/files/upload", headers=self._headers(), json=payload)
            if r.status_code == 200:
                return r.json()
            return {"ok": False, "status_code": r.status_code, "error": r.text[:300]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def download_file(self, file_id: str, dest_dir: Path) -> Path | None:
        if not self.pi_url or not self.token or not file_id.strip():
            return None
        dest_dir.mkdir(parents=True, exist_ok=True)
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                r = await client.get(f"{self.pi_url}/files/{file_id.strip()}", headers=self._headers())
            if r.status_code != 200:
                return None
            disp = r.headers.get("content-disposition", "")
            filename = f"{file_id}.bin"
            if "filename=" in disp:
                filename = disp.split("filename=", 1)[1].strip().strip('"').strip("'")
            out = dest_dir / Path(filename).name
            out.write_bytes(r.content)
            return out
        except Exception:
            return None
