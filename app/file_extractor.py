"""Extract text from uploaded files (PDF, Word, spreadsheets, plain text).

El inventario de un cliente casi nunca llega en PDF: llega en una planilla —el
export de vCenter, de la calculadora de AWS, o una tabla que alguien escribió a
mano—. Por eso .xlsx y .csv se leen como tabla y se pasan como filas de texto
con el separador ` | `: el modelo tiene que ver qué columna es cuál para armar
la cotización, y un volcado sin estructura lo obliga a adivinar.

El tipo se resuelve por mimetype y, si no alcanza, por la extensión: el browser
manda `application/octet-stream` para un .csv más seguido de lo que uno espera.
"""

import csv
import io
import logging

logger = logging.getLogger(__name__)

SUPPORTED_TYPES = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.ms-excel": "xlsx",
    "text/csv": "csv",
    "application/csv": "csv",
    "text/plain": "text",
    "text/markdown": "text",
}

_BY_EXT = {
    "pdf": "pdf", "docx": "docx",
    "xlsx": "xlsx", "xlsm": "xlsx", "xls": "xlsx",
    "csv": "csv", "tsv": "csv",
    "txt": "text", "md": "text", "json": "text", "yaml": "text", "yml": "text",
}

SUPPORTED_EXTENSIONS = sorted(_BY_EXT)

MAX_CHARS = 50_000  # Limit extracted text to avoid token overflow
MAX_ROWS = 2_000    # Un export de inventario con más filas que esto no es un inventario


def _truncate(text: str) -> str:
    """Corta a MAX_CHARS sin partir palabras y deja marca visible.

    Antes cada extractor hacía `text[:MAX_CHARS]` y chau: cortaba a media
    palabra y no dejaba rastro. El modelo recibía un texto que terminaba
    abruptamente y no sabía que faltaba —intentaba cotizarlo como si estuviera
    completo. Ahora se corta en el último espacio antes del límite y se agrega
    una línea que dice cuánto se recortó.
    """
    if len(text) <= MAX_CHARS:
        return text
    # Último espacio antes del límite: no partir media palabra.
    corte = text.rfind(" ", 0, MAX_CHARS)
    if corte < MAX_CHARS // 2:
        corte = MAX_CHARS  # si el espacio está muy atrás, cortar igual
    original = len(text)
    return (text[:corte].rstrip()
            + f"\n… [truncated — {original} chars total, showing first {corte}]")


def _tipo(mimetype: str, filename: str) -> str | None:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    # La extensión gana: el mimetype del browser miente más seguido que el
    # nombre que eligió el usuario (un .csv suele viajar como octet-stream).
    return _BY_EXT.get(ext) or SUPPORTED_TYPES.get(mimetype)


def extract_text(content: bytes, mimetype: str, filename: str = "") -> str:
    """Extract text from file content based on mimetype (o extensión)."""
    file_type = _tipo(mimetype or "", filename or "")
    if not file_type:
        if mimetype == "application/octet-stream":
            return ""
        raise ValueError(
            f"Tipo de archivo no soportado: {mimetype or filename}. "
            f"Se aceptan: {', '.join(SUPPORTED_EXTENSIONS)}"
        )

    if file_type == "pdf":
        return _extract_pdf(content)
    if file_type == "docx":
        return _extract_docx(content)
    if file_type == "xlsx":
        return _extract_xlsx(content)
    if file_type == "csv":
        return _extract_csv(content)
    if file_type == "text":
        return _truncate(content.decode("utf-8", errors="replace"))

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
    return _truncate(full_text)


def _extract_docx(content: bytes) -> str:
    from docx import Document

    doc = Document(io.BytesIO(content))
    paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
    # Un inventario en Word está en una tabla, no en párrafos: sin esto el
    # archivo se leía vacío y el usuario veía "no se pudo extraer texto".
    for t in doc.tables:
        for fila in t.rows:
            celdas = [c.text.strip() for c in fila.cells]
            if any(celdas):
                paragraphs.append(" | ".join(celdas))
    full_text = "\n".join(paragraphs)
    logger.info("DOCX extracted: %d bloques, %d chars", len(paragraphs), len(full_text))
    return _truncate(full_text)


def _fila_texto(valores) -> str:
    return " | ".join("" if v is None else str(v).strip() for v in valores)


def _extract_xlsx(content: bytes) -> str:
    from openpyxl import load_workbook

    # read_only + data_only: interesa el valor calculado, no la fórmula, y una
    # planilla de inventario puede traer miles de filas con formato.
    wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    partes: list[str] = []
    filas = 0
    for ws in wb.worksheets:
        if filas >= MAX_ROWS:
            break
        partes.append(f"# Hoja: {ws.title}")
        for valores in ws.iter_rows(values_only=True):
            if filas >= MAX_ROWS:
                partes.append("… (planilla recortada)")
                break
            if not any(v is not None and str(v).strip() for v in valores):
                continue
            partes.append(_fila_texto(valores))
            filas += 1
    hojas = len(wb.worksheets)
    wb.close()
    texto = "\n".join(partes)
    logger.info("XLSX extracted: %d hojas, %d filas, %d chars", hojas, filas, len(texto))
    return _truncate(texto)


def _extract_csv(content: bytes) -> str:
    crudo = content.decode("utf-8-sig", errors="replace")
    try:
        # El separador se detecta: un export en español suele venir con `;`.
        dialecto = csv.Sniffer().sniff(crudo[:4096], delimiters=",;\t|")
    except csv.Error:
        dialecto = csv.excel
    filas = []
    for i, fila in enumerate(csv.reader(io.StringIO(crudo), dialecto)):
        if i >= MAX_ROWS:
            filas.append("… (archivo recortado)")
            break
        if any(c.strip() for c in fila):
            filas.append(_fila_texto(fila))
    texto = "\n".join(filas)
    logger.info("CSV extracted: %d filas, %d chars", len(filas), len(texto))
    return _truncate(texto)
