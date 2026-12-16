"""Deep file, document, media, and codebase analyzer with grounded citations."""

from __future__ import annotations

import asyncio
import csv
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from config import JarvisConfig
from file_bridge import PiFileBridge
from ws_client import PiWebSocketClient


class DeepAnalyzer:
    """Analyzes PDFs, DOCX, XLSX/CSV, images, and codebases from `tonypi` `file_id` or local paths."""

    def __init__(
        self,
        config: JarvisConfig,
        genai_client: Any,
        ws_client: PiWebSocketClient,
        file_bridge: PiFileBridge,
    ) -> None:
        self.config = config
        self.client = genai_client
        self.ws_client = ws_client
        self.file_bridge = file_bridge

    async def analyze(
        self,
        query: str = "Summarize this concisely with exact references.",
        file_id: str = "",
        local_path: str = "",
        session_id: str = "default",
        job_id: str = "",
    ) -> dict[str, Any]:
        target: Path | None = None
        if file_id.strip():
            await self.ws_client.emit_step(session_id, job_id, "reading_file", f"Pulling file {file_id} from tonypi", "")
            dl_dir = self.config.data_dir / "tmp" / "analyzer"
            target = await self.file_bridge.download_file(file_id.strip(), dl_dir)
            if target is None:
                return {"ok": False, "error": f"Could not download file_id={file_id} from tonypi"}
        elif local_path.strip():
            cand = Path(local_path.strip()).expanduser().resolve()
            if not cand.exists():
                return {"ok": False, "error": f"Path not found: {cand}"}
            target = cand
        else:
            return {"ok": False, "error": "Provide either file_id or local_path"}

        await self.ws_client.emit_step(session_id, job_id, "reading_file", f"Analyzing {target.name}", str(target))

        if target.is_dir():
            return await self._analyze_repo(target, query, session_id, job_id)

        ext = target.suffix.lower()
        if ext in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
            return await self._analyze_image(target, query, session_id, job_id)

        extracted = await asyncio.to_thread(self._extract_text, target)
        if not extracted.strip():
            return {"ok": False, "path": str(target), "error": f"No readable text extracted from {target.name}"}

        summary = await self._summarize_grounded(target.name, extracted[:24000], query)
        await self.ws_client.emit_step(session_id, job_id, "completed", f"Analyzed {target.name}", summary[:160])
        return {"ok": True, "path": str(target), "chars": len(extracted), "summary": summary}

    def _extract_text(self, path: Path) -> str:
        ext = path.suffix.lower()
        if ext == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(str(path))
            parts = []
            for idx, page in enumerate(reader.pages[:40], 1):
                txt = (page.extract_text() or "").strip()
                if txt:
                    parts.append(f"[Page {idx}]\n{txt}")
            return "\n\n".join(parts)

        if ext == ".docx":
            with zipfile.ZipFile(path, "r") as zf:
                xml_bytes = zf.read("word/document.xml")
            root = ET.fromstring(xml_bytes)
            paras = []
            for p in root.iter():
                if p.tag.endswith("}p"):
                    texts = [t.text for t in p.iter() if t.tag.endswith("}t") and t.text]
                    if texts:
                        paras.append("".join(texts))
            return "\n".join(paras)

        if ext in {".xlsx", ".xlsm"}:
            import openpyxl

            wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
            out = []
            for name in wb.sheetnames[:8]:
                ws = wb[name]
                out.append(f"[Sheet: {name}]")
                for r_idx, row in enumerate(ws.iter_rows(values_only=True), 1):
                    if r_idx > 100:
                        break
                    vals = [str(c) if c is not None else "" for c in row]
                    if any(vals):
                        out.append(f"Row {r_idx}: " + " | ".join(vals))
            return "\n".join(out)

        if ext == ".csv":
            out = []
            with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
                for idx, row in enumerate(csv.reader(fh), 1):
                    if idx > 150:
                        break
                    out.append(f"Line {idx}: " + " | ".join(row))
            return "\n".join(out)

        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(f"{i}: {ln}" for i, ln in enumerate(lines[:500], 1))

    async def _analyze_image(self, path: Path, query: str, session_id: str, job_id: str) -> dict[str, Any]:
        if self.client is None:
            return {"ok": False, "error": "Gemini client not configured for vision analysis"}
        from google.genai import types

        mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        resp = await asyncio.to_thread(
            self.client.models.generate_content,
            model=self.config.gemini_model,
            contents=[
                types.Part.from_bytes(data=path.read_bytes(), mime_type=mime),
                types.Part.from_text(text=f"Describe and answer strictly based on this image ({path.name}): {query}"),
            ],
        )
        ans = (resp.text or "").strip()
        await self.ws_client.emit_step(session_id, job_id, "completed", f"Analyzed image {path.name}", ans[:160])
        return {"ok": True, "path": str(path), "summary": ans}

    async def _analyze_repo(self, root: Path, query: str, session_id: str, job_id: str) -> dict[str, Any]:
        snippets: list[str] = []
        skip = {".git", ".venv", "node_modules", "__pycache__", "build", ".gradle"}
        count = 0
        for p in sorted(root.rglob("*")):
            if any(part in skip for part in p.parts) or not p.is_file():
                continue
            if p.suffix.lower() not in {".py", ".kt", ".ts", ".js", ".md", ".json", ".yaml", ".yml"}:
                continue
            rel = p.relative_to(root).as_posix()
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            numbered = "\n".join(f"{i}: {ln}" for i, ln in enumerate(lines[:80], 1))
            snippets.append(f"=== {rel} ===\n{numbered}")
            count += 1
            if count >= 20 or sum(len(s) for s in snippets) > 22000:
                break
        combined = "\n\n".join(snippets)
        summary = await self._summarize_grounded(root.name, combined, query)
        await self.ws_client.emit_step(session_id, job_id, "completed", f"Analyzed repo {root.name}", f"files={count}")
        return {"ok": True, "path": str(root), "files_scanned": count, "summary": summary}

    async def _summarize_grounded(self, name: str, text: str, query: str) -> str:
        if self.client is None:
            return text[:1500]
        prompt = (
            f"Analyze `{name}` strictly from the provided content. Cite exact page/row/line numbers. "
            f"Never fabricate missing details.\n\nQuestion: {query}\n\nContent:\n{text}"
        )
        resp = await asyncio.to_thread(
            self.client.models.generate_content,
            model=self.config.gemini_model,
            contents=prompt,
        )
        return (resp.text or "").strip()
