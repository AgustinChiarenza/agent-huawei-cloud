"""Extract text from uploaded files (PDF, Word)."""

import io
import logging

logger = logging.getLogger(__name__)

SUPPORTED_TYPES = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
}

MAX_CHARS = 50_000  # Limit extracted text to avoid token overflow


def extract_text(content: bytes, mimetype: str) -> str:
    """Extract text from file content based on mimetype."""
    file_type = SUPPORTED_TYPES.get(mimetype)
    if not file_type:
        # Try extension-based detection
        if mimetype == "application/octet-stream":
            return ""
        raise ValueError(f"Tipo de archivo no soportado: {mimetype}")

    if file_type == "pdf":
        return _extract_pdf(content)
    if file_type == "docx":
        return _extract_docx(content)

    return ""


def _extract_pdf(content: bytes) -> str:
    from PyPDF2 import PdfReader

    reader = PdfReader(io.BytesIO(content))
    pages = []
    for page in reader.pages:
        text = page.extract_text()
        if text:
            pages.append(text)

    full_text = "\n\n".join(pages)
    logger.info("PDF extracted: %d pages, %d chars", len(reader.pages), len(full_text))
    return full_text[:MAX_CHARS]


def _extract_docx(content: bytes) -> str:
    from docx import Document

    doc = Document(io.BytesIO(content))
    paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
    full_text = "\n\n".join(paragraphs)
    logger.info("DOCX extracted: %d paragraphs, %d chars", len(paragraphs), len(full_text))
    return full_text[:MAX_CHARS]
