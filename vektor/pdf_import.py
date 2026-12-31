"""Read the text layer of a small PDF without executing document actions."""
from __future__ import annotations
import io
import re
from collections import Counter
import sys
from pathlib import Path
from .contracts import ContractError, MAX_CHARS


def join_transcript_pages(pages: list[str]) -> str:
    """Repair layout wraps only in PDFs with repeated speaker prefixes.

    Keep plain unstructured PDFs unchanged; strip only an identical leading
    header on later pages and explicit page-number footers.
    """
    lines = [[row.strip() for row in p.splitlines() if row.strip()] for p in pages]
    label = re.compile(r"^([^:]{1,60}):\s*.+$")
    prefixes = Counter(m[1].strip() for page in lines for row in page if (m := label.match(row)))
    if max(prefixes.values(),default=0) < 2:
        return "\n".join(pages)

    # Match only an identical prefix across pages before a speaker turn.
    # A bare page number may vary if it matches each physical page number
    # AND follows a shared heading. Never append a repeated running header
    # to the previous speaker. Retain first-page title/date once.
    common_count = 0
    if len(lines) > 1:
        for i in range(min(6, *(len(page) for page in lines))):
            column = [page[i] for page in lines]
            if any(label.match(row) for row in column):
                break
            if len(set(column)) == 1 or (common_count and all(
                re.fullmatch(rf"{n}(?:\s*/\s*{len(lines)})?", row)
                for n, row in enumerate(column, 1)
            )):
                common_count += 1
            else:
                break

    out = []
    active = False
    for n,page in enumerate(lines,1):
        if n>1 and common_count:
            page = page[common_count:]
        if page and re.fullmatch(rf"{n}\s*/\s*{len(pages)}",page[-1]):
            page=page[:-1]
        for row in page:
            m = label.match(row)
            if m:
                out.append(row); active=True
            elif active:
                out[-1] += " " + row
            else:
                out.append(row)

    return "\n".join(out)


def read_pdf(raw: bytes, *, document=False) -> str:
    # The pinned pure-Python extractor is shipped with the project, including
    # its distribution metadata and license, to work in PyCharm offline.
    vendor = str(Path(__file__).resolve().parents[1] / "vendor")
    if vendor not in sys.path:
        sys.path.insert(0, vendor)
    try:
        from pypdf import PdfReader
    except ImportError:
        raise ContractError("Модуль чтения PDF отсутствует. Установите pypdf==6.21.4.") from None
    try:
        if not raw.startswith(b"%PDF-"):
            raise ContractError("Файл не является PDF.")
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted:
            raise ContractError("PDF защищён паролем. Сохраните незашифрованную копию.")
        if len(reader.pages) > 60:
            raise ContractError("Не более 60 страниц PDF. Разделите документ на части.")
        pages, missing, count = [], [], 0
        for number, page in enumerate(reader.pages, 1):
            text = (page.extract_text() or "").strip()
            if not text:
                missing.append(number)
                continue
            count += len(text) + bool(pages)
            if count > MAX_CHARS:
                raise ContractError(f"Текст PDF превышает {MAX_CHARS} символов. Разделите расшифровку.")
            pages.append(text)
        if missing or not pages:
            raise ContractError("В PDF есть страницы без текстового слоя. Выполните OCR или экспортируйте исходную расшифровку в TXT/DOCX.")
        # Materials are not dialogues; do not merge their layout as speaker turns.
        return "\n".join(pages) if document else join_transcript_pages(pages)
    except ContractError:
        raise
    except Exception:
        raise ContractError("Не удалось прочитать PDF. Проверьте файл или сохраните текстовую копию.") from None
