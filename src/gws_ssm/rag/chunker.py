"""Split OCR output into overlapping, page-aware chunks for embedding."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    doc_id: str
    page_number: int
    text: str
    min_confidence: float


def _chunk_id(doc_id: str, page: int, idx: int, text: str) -> str:
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]
    return f"{doc_id}:{page}:{idx}:{digest}"


def chunk_ocr_result(
    doc_id: str,
    ocr_result: dict[str, Any],
    max_chars: int = 1500,
    overlap_chars: int = 200,
) -> list[Chunk]:
    """Pack OCR paragraphs into chunks of at most ``max_chars``.

    Paragraphs are never split mid-way unless a single one exceeds ``max_chars``.
    Chunks do not cross page boundaries so each keeps an accurate page reference.
    The trailing ``overlap_chars`` of a full chunk are carried into the next one.
    Each chunk records the lowest OCR confidence among its paragraphs so doubtful
    text can be flagged downstream.
    """
    chunks: list[Chunk] = []

    for page in ocr_result.get("pages", []):
        page_no = int(page.get("page_number", 0))
        buf = ""
        buf_conf = 1.0
        idx = 0
        fresh = False  # buf holds new text, not just carried-over overlap

        def flush(final: bool = False) -> None:
            nonlocal buf, buf_conf, idx, fresh
            text = buf.strip()
            if not text or not fresh:
                if final:
                    buf, buf_conf = "", 1.0
                return
            chunks.append(
                Chunk(_chunk_id(doc_id, page_no, idx, text), doc_id, page_no, text, buf_conf)
            )
            idx += 1
            fresh = False
            if final or overlap_chars <= 0:
                buf, buf_conf = "", 1.0
            else:
                buf, buf_conf = text[-overlap_chars:] + "\n", 1.0

        for para in page.get("paragraphs", []):
            text = (para.get("text") or "").strip()
            if not text:
                continue
            conf = float(para.get("confidence", 1.0))

            # Oversized single paragraph: hard-split it.
            while len(text) > max_chars:
                if buf.strip():
                    flush()
                piece, text = text[:max_chars], text[max_chars - overlap_chars :]
                buf, buf_conf, fresh = piece, min(buf_conf, conf), True
                flush()

            if len(buf) + len(text) + 1 > max_chars and buf.strip():
                flush()
                if len(buf) + len(text) + 1 > max_chars:
                    # Carried-over overlap would push the chunk past max_chars; drop it.
                    buf, buf_conf = "", 1.0
            buf += text + "\n"
            buf_conf = min(buf_conf, conf)
            fresh = True

        flush(final=True)

    return chunks
