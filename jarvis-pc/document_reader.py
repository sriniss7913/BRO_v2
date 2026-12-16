"""Shared document and image extractor for B.R.O. (PyMuPDF, Pillow, DOCX, XLSX, PPTX, text)."""

from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import Any


_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
_TEXT_EXTS = {
    ".txt", ".md", ".csv", ".json", ".log", ".py", ".kt", ".kts",
    ".yaml", ".yml", ".toml", ".xml", ".html", ".ini", ".cfg", ".sh",
}


def _pil_to_jpeg_b64(img: Any, max_dim: int = 1600, quality: int = 85) -> str:
    from PIL import Image

    if img.mode != "RGB":
        img = img.convert("RGB")
    w, h = img.size
    longest = max(w, h)
    if longest > max_dim:
        scale = max_dim / float(longest)
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def extract_file_for_llm(
    path: str | Path,
    max_image_pages: int = 6,
    force_vision: bool = False,
) -> dict[str, Any]:
    """Extract text and/or base64 JPEG page/image renders from a local file for LLM consumption."""
    p = Path(path)
    if not p.exists() or not p.is_file():
        raise FileNotFoundError(f"File not found: {p}")

    ext = p.suffix.lower()
    filename = p.name
    images_b64: list[dict[str, str]] = []

    if ext in _IMAGE_EXTS:
        from PIL import Image

        with Image.open(p) as im:
            b64 = _pil_to_jpeg_b64(im, max_dim=1600, quality=85)
        images_b64.append({"mime": "image/jpeg", "b64": b64, "label": filename})
        return {
            "kind": "image",
            "filename": filename,
            "text": "",
            "images_b64": images_b64,
            "meta": {"pages": 1, "truncated": False},
        }

    if ext == ".pdf":
        import pymupdf as fitz
        from PIL import Image

        doc = fitz.open(str(p))
        total_pages = len(doc)
        text_parts: list[str] = []
        truncated = False
        try:
            for idx in range(total_pages):
                page = doc.load_page(idx)
                page_txt = (page.get_text("text") or "").strip()
                if page_txt:
                    text_parts.append(f"--- Page {idx + 1} ---\n{page_txt}")
                needs_vision = force_vision or (len(page_txt) < 40)
                if needs_vision:
                    if len(images_b64) < max_image_pages:
                        pix = page.get_pixmap(dpi=150, alpha=False)
                        im = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                        b64 = _pil_to_jpeg_b64(im, max_dim=1600, quality=85)
                        images_b64.append({"mime": "image/jpeg", "b64": b64, "label": f"page {idx + 1}"})
                    else:
                        truncated = True
        finally:
            doc.close()

        full_text = "\n\n".join(text_parts)
        if len(full_text) > 150_000:
            full_text = full_text[:150_000] + "\n...[truncated at 150,000 chars]"
            truncated = True
        return {
            "kind": "pdf",
            "filename": filename,
            "text": full_text,
            "images_b64": images_b64,
            "meta": {"pages": total_pages, "truncated": truncated},
        }

    if ext == ".docx":
        from docx import Document

        doc = Document(str(p))
        parts: list[str] = []
        for para in doc.paragraphs:
            t = para.text.strip()
            if t:
                parts.append(t)
        for tbl in doc.tables:
            rows_md: list[str] = []
            for r_idx, row in enumerate(tbl.rows):
                cells = [c.text.strip().replace("\n", " ").replace("|", "\\|") for c in row.cells]
                rows_md.append("| " + " | ".join(cells) + " |")
                if r_idx == 0:
                    rows_md.append("| " + " | ".join(["---"] * len(cells)) + " |")
            if rows_md:
                parts.append("\n".join(rows_md))
        full_text = "\n\n".join(parts)
        truncated = len(full_text) > 150_000
        if truncated:
            full_text = full_text[:150_000] + "\n...[truncated]"
        return {
            "kind": "document",
            "filename": filename,
            "text": full_text,
            "images_b64": [],
            "meta": {"pages": 1, "truncated": truncated},
        }

    if ext in (".xlsx", ".xlsm"):
        import openpyxl

        wb = openpyxl.load_workbook(str(p), read_only=True, data_only=True)
        parts = []
        truncated = False
        try:
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                sheet_lines = [f"### Sheet: {sheet_name}"]
                row_count = 0
                for row in ws.iter_rows(values_only=True):
                    if row_count >= 500:
                        sheet_lines.append("...[truncated at 500 rows]")
                        truncated = True
                        break
                    vals = ["" if v is None else str(v) for v in row]
                    if any(v.strip() for v in vals):
                        sheet_lines.append(" | ".join(vals))
                        row_count += 1
                parts.append("\n".join(sheet_lines))
        finally:
            wb.close()
        full_text = "\n\n".join(parts)
        if len(full_text) > 150_000:
            full_text = full_text[:150_000] + "\n...[truncated]"
            truncated = True
        return {
            "kind": "document",
            "filename": filename,
            "text": full_text,
            "images_b64": [],
            "meta": {"pages": len(wb.sheetnames), "truncated": truncated},
        }

    if ext == ".pptx":
        from pptx import Presentation

        prs = Presentation(str(p))
        parts = []
        for idx, slide in enumerate(prs.slides, start=1):
            slide_lines = [f"--- Slide {idx} ---"]
            for shape in slide.shapes:
                if getattr(shape, "has_text_frame", False):
                    t = shape.text_frame.text.strip()
                    if t:
                        slide_lines.append(t)
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                notes = slide.notes_slide.notes_text_frame.text.strip()
                if notes:
                    slide_lines.append(f"[Notes]: {notes}")
            parts.append("\n".join(slide_lines))
        full_text = "\n\n".join(parts)
        truncated = len(full_text) > 150_000
        if truncated:
            full_text = full_text[:150_000] + "\n...[truncated]"
        return {
            "kind": "document",
            "filename": filename,
            "text": full_text,
            "images_b64": [],
            "meta": {"pages": len(prs.slides), "truncated": truncated},
        }

    # Plain text / code fallback
    raw = p.read_text(encoding="utf-8", errors="replace")
    truncated = len(raw) > 150_000
    if truncated:
        raw = raw[:150_000] + "\n...[truncated at 150,000 chars]"
    return {
        "kind": "text",
        "filename": filename,
        "text": raw,
        "images_b64": [],
        "meta": {"pages": 1, "truncated": truncated},
    }
