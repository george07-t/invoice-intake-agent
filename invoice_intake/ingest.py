"""Turn a folder of mixed PDFs and scans into pages the model can read.

Three input shapes appear in the sample set and each needs different handling:

  1. PDF with a text layer      (invoice_01/02/03)
  2. PDF containing only a scan (invoice_09)
  3. JPG scan                   (invoice_04..08, 10..12)

Non-obvious finding, verified on these files: the "text layer" PDFs use
NON-EMBEDDED Adobe-Japan1 CID fonts (HeiseiKakuGo-W5 / UniJIS-UCS2-H).

    pdftotext (poppler) -> "Syntax Error: Unknown character collection
                            'Adobe-Japan1'"  -> garbage output
    pypdf / PyPDF2      -> unreliable for the same reason
    PyMuPDF (fitz)      -> clean, correctly ordered Japanese text

So the library choice here is load-bearing, not cosmetic. Reach for the obvious
tool and the three easiest invoices in the set silently produce nothing.
"""

from __future__ import annotations

import base64
import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import fitz  # PyMuPDF

from .config import PAGE_DIR, SETTINGS

# A page with fewer extractable characters than this is treated as a scan.
TEXT_LAYER_MIN_CHARS = 40

# Cap the long edge so token cost stays predictable without losing digit detail.
MAX_LONG_EDGE_PX = 2200

SUPPORTED_SUFFIXES = {".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff"}


@dataclass
class Page:
    index: int
    png_path: Path
    text_layer: Optional[str] = None

    @property
    def has_text_layer(self) -> bool:
        return bool(self.text_layer and len(self.text_layer.strip()) >= TEXT_LAYER_MIN_CHARS)

    def as_data_url(self) -> str:
        payload = base64.b64encode(self.png_path.read_bytes()).decode("ascii")
        return f"data:image/png;base64,{payload}"


@dataclass
class Document:
    """One source file. Multi-page files stay together as ONE invoice.

    invoice_02.pdf is two pages, 26 line items, with the 小計/合計 block printed
    only on page 2. Splitting it would produce two invoices that each fail the
    arithmetic check, so pages of a file are always extracted in a single call.
    """

    source: Path
    pages: list[Page] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.source.name

    @property
    def kind(self) -> str:
        if self.source.suffix.lower() != ".pdf":
            return "scan-image"
        return "pdf-text" if any(p.has_text_layer for p in self.pages) else "pdf-scan"

    @property
    def combined_text_layer(self) -> Optional[str]:
        chunks = [p.text_layer for p in self.pages if p.has_text_layer]
        if not chunks:
            return None
        return "\n\n--- page break ---\n\n".join(chunks)


def _shrink_if_needed(pix: "fitz.Pixmap") -> bytes:
    """Return PNG bytes, downscaled only if the page is larger than we need."""
    data = pix.tobytes("png")
    if max(pix.width, pix.height) <= MAX_LONG_EDGE_PX:
        return data
    try:
        from PIL import Image
    except ImportError:
        return data
    with Image.open(io.BytesIO(data)) as img:
        scale = MAX_LONG_EDGE_PX / max(img.size)
        resized = img.resize(
            (int(img.width * scale), int(img.height * scale)), Image.LANCZOS
        )
        buffer = io.BytesIO()
        resized.save(buffer, format="PNG")
        return buffer.getvalue()


def load_document(path: Path, dpi: Optional[int] = None) -> Document:
    """Render every page to PNG and pull the text layer where one exists."""
    dpi = dpi or SETTINGS.render_dpi
    PAGE_DIR.mkdir(parents=True, exist_ok=True)
    document = Document(source=path)

    # fitz opens images as single-page documents too, so one code path covers
    # PDFs and JPGs alike.
    with fitz.open(path) as pdf:
        for index, page in enumerate(pdf):
            text = page.get_text().strip() if path.suffix.lower() == ".pdf" else ""
            pixmap = page.get_pixmap(dpi=dpi)
            png_path = PAGE_DIR / f"{path.stem}_p{index + 1}.png"
            png_path.write_bytes(_shrink_if_needed(pixmap))
            document.pages.append(
                Page(index=index, png_path=png_path, text_layer=text or None)
            )
    return document


def discover(invoice_dir: Path) -> list[Path]:
    return sorted(
        p
        for p in invoice_dir.iterdir()
        if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES
    )


def load_all(invoice_dir: Path, dpi: Optional[int] = None) -> list[Document]:
    return [load_document(path, dpi=dpi) for path in discover(invoice_dir)]
