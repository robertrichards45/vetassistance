import io
import os
import re

import pdfplumber

MAX_PDF_TEXT = 800000
PDF_TEXT_SUFFIX = ".pdf-text-v3.txt"

_TESSERACT_PATHS = [
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
]

def _configure_tesseract() -> None:
    try:
        import pytesseract
    except Exception:
        return
    for path in _TESSERACT_PATHS:
        if os.path.exists(path):
            pytesseract.pytesseract.tesseract_cmd = path
            break

def _ocr_image(image) -> str:
    try:
        import pytesseract
    except Exception:
        return ""
    _configure_tesseract()
    try:
        return pytesseract.image_to_string(image, timeout=20) or ""
    except Exception:
        return ""

def _ocr_pdf_page(page) -> str:
    from PIL import Image

    # Bound the render size for oversized pages.
    longest_side = max(page.rect.width, page.rect.height, 1)
    dpi = max(1, min(200, int(216000 / longest_side)))
    pix = page.get_pixmap(dpi=dpi, alpha=False)
    with Image.frombytes("RGB", (pix.width, pix.height), pix.samples) as image:
        return _ocr_image(image).strip()


def _widget_answer(widget, document) -> str:
    import fitz

    field_type = widget.field_type
    if field_type in (fitz.PDF_WIDGET_TYPE_SIGNATURE, fitz.PDF_WIDGET_TYPE_BUTTON):
        return ""
    value = widget.field_value
    if field_type in (fitz.PDF_WIDGET_TYPE_CHECKBOX, fitz.PDF_WIDGET_TYPE_RADIOBUTTON):
        state = document.xref_get_key(widget.xref, "AS")[1].lstrip("/")
        selected = str(value or "").removeprefix("/")
        if state in ("null", "Off", ""):
            # Some PDF editors save the field value but omit its visible appearance.
            if not selected or selected == "Off":
                return ""
            if field_type == fitz.PDF_WIDGET_TYPE_RADIOBUTTON and selected != widget.on_state():
                return ""
            state = selected
        if field_type == fitz.PDF_WIDGET_TYPE_RADIOBUTTON:
            return f"Selected ({state})"
        return "Checked" if state in ("Yes", "On", "1") else f"Checked ({state})"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item).strip() for item in value if str(item).strip())
    return str(value).strip() if value is not None else ""


def _xfa_answers(source: str | bytes, field_labels: dict, filled_fields: set) -> list[str]:
    from defusedxml import ElementTree
    from defusedxml.common import DefusedXmlException
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError
    from pypdf.generic import ArrayObject, StreamObject
    from xml.etree.ElementTree import ParseError

    try:
        reader = PdfReader(io.BytesIO(source) if isinstance(source, bytes) else source)
        xfa = reader.trailer["/Root"]["/AcroForm"]["/XFA"]
        if isinstance(xfa, ArrayObject):
            packets = iter(xfa)
            xfa = next((packet.get_object() for name, packet in zip(packets, packets) if name == "datasets"), None)
        if not isinstance(xfa, StreamObject):
            return []
        datasets = xfa.get_data()
        if not datasets or len(datasets) > MAX_PDF_TEXT:
            return []
        root = ElementTree.fromstring(datasets, forbid_dtd=True)
        data = root.find(".//{http://www.xfa.org/schema/xfa-data/1.0/}data")
        if data is None:
            return []
    except (PdfReadError, ParseError, DefusedXmlException, KeyError, OSError, TypeError, ValueError):
        return []

    answers = []
    for field in data.iter():
        if len(field):
            continue
        name = field.tag.rsplit("}", 1)[-1]
        value = (field.text or "").strip()
        if value and (name, value) not in filled_fields:
            label = field_labels.get(name, name)
            answers.append(f"{label}: {value}")
    return answers


def extract_pdf_text(source: str | bytes) -> str:
    """Read visible text and saved form answers from a path or an in-memory PDF."""
    import fitz

    answers = []
    page_texts = []
    field_labels = {}
    filled_fields = set()
    try:
        pdf = fitz.open(stream=source, filetype="pdf") if isinstance(source, bytes) else fitz.open(source)
    except (RuntimeError, ValueError):
        # Retain the older text parser as a fallback for PDFs MuPDF cannot open.
        try:
            with pdfplumber.open(io.BytesIO(source) if isinstance(source, bytes) else source) as other_pdf:
                return "\n\n".join(f"Page {i} body text:\n{page.extract_text() or ''}" for i, page in enumerate(other_pdf.pages, 1))[:MAX_PDF_TEXT]
        except Exception:
            return ""

    with pdf:
        for page in pdf:
            page_answers = []
            try:
                for widget in page.widgets():
                    name = widget.field_name or ""
                    field_name = name.rsplit(".", 1)[-1]
                    short_name = re.sub(r"\[\d+\]$", "", field_name)
                    label = " ".join((widget.field_label or field_name).split())
                    if short_name and label:
                        field_labels.setdefault(short_name, label)
                    answer = _widget_answer(widget, pdf)
                    if label and answer:
                        page_answers.append(f"{label}: {answer}")
                        filled_fields.add((short_name, str(widget.field_value).strip().removeprefix("/")))
            except (RuntimeError, ValueError):
                pass

            try:
                for annotation in page.annots(types=(fitz.PDF_ANNOT_FREE_TEXT,)):
                    answer = (annotation.info.get("content") or "").strip()
                    if answer:
                        page_answers.append(f"Added text: {answer}")
            except (RuntimeError, ValueError):
                pass

            if page_answers:
                answers.append(f"Page {page.number + 1} form answers:\n" + "\n".join(dict.fromkeys(page_answers)))
            text = ""
            try:
                text = page.get_text(sort=True).strip()
                if (not text and not page_answers) or (len(text) < 80 and page.get_images()):
                    scanned_text = _ocr_pdf_page(page)
                    if scanned_text and text not in scanned_text:
                        text = "\n".join(part for part in (text, scanned_text) if part)
                    elif scanned_text:
                        text = scanned_text
                if text:
                    page_texts.append(f"Page {page.number + 1} body text:\n{text}")
            except (RuntimeError, ValueError):
                # Keep answers and other pages when a single page cannot be rendered.
                if text:
                    page_texts.append(f"Page {page.number + 1} body text:\n{text}")

        if pdf.xref_get_key(pdf.pdf_catalog(), "AcroForm/XFA")[0] != "null":
            xfa = _xfa_answers(source, field_labels, filled_fields)
            if xfa:
                answers.append("Page unknown form answers:\n" + "\n".join(xfa))

    # Put form answers first so long instructions do not crowd them out of AI prompts.
    return "\n\n".join(answers + page_texts)[:MAX_PDF_TEXT]


def document_text_path(storage_path: str) -> str:
    suffix = PDF_TEXT_SUFFIX if storage_path.lower().endswith(".pdf") else ".txt"
    return storage_path + suffix


def has_current_document_text(doc) -> bool:
    if not doc.extracted_text_path or not os.path.isfile(doc.extracted_text_path):
        return False
    if doc.storage_path and doc.storage_path.lower().endswith(".pdf") and os.path.isfile(doc.storage_path):
        return doc.extracted_text_path == document_text_path(doc.storage_path)
    return True


def read_document_text(doc) -> str:
    if has_current_document_text(doc):
        try:
            with open(doc.extracted_text_path, encoding="utf-8", errors="ignore") as saved:
                text = saved.read()
                if text.strip() or doc.extracted_text_path.endswith(PDF_TEXT_SUFFIX):
                    return text
        except OSError:
            pass
    return extract_text(doc.storage_path) if doc.storage_path else ""


def _extract_docx(path: str) -> str:
    try:
        import docx2txt
    except Exception:
        return ""
    try:
        return docx2txt.process(path) or ""
    except Exception:
        return ""

def extract_text(path: str) -> str:
    if not os.path.exists(path):
        return ""
    ext = os.path.splitext(path.lower())[1]
    if ext == ".pdf":
        return extract_pdf_text(path)
    if ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp", ".heic", ".heif"):
        try:
            from PIL import Image
        except Exception:
            return ""
        try:
            if ext in (".heic", ".heif"):
                try:
                    from pillow_heif import register_heif_opener
                    register_heif_opener()
                except Exception:
                    pass
            img = Image.open(path)
            return _ocr_image(img)[:800000]
        except Exception:
            try:
                import imageio.v3 as iio
            except Exception:
                return ""
            try:
                arr = iio.imread(path)
                from PIL import Image
                img = Image.fromarray(arr)
                return _ocr_image(img)[:800000]
            except Exception:
                return ""
    if ext == ".docx":
        return _extract_docx(path)[:800000]
    if ext in (".txt", ".md"):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                return f.read()[:800000]
        except Exception:
            return ""
    return ""
