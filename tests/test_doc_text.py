from types import SimpleNamespace

import fitz
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, TextStringObject

from app.services import decision_letter, doc_text


def _fillable_pdf(path):
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((50, 40), "Claim form instructions")
        for row, (label, field_type, value) in enumerate((
            ("Remarks", fitz.PDF_WIDGET_TYPE_TEXT, "Synthetic typed answer"),
            ("Evidence attached", fitz.PDF_WIDGET_TYPE_CHECKBOX, "Yes"),
            ("Separate claim", fitz.PDF_WIDGET_TYPE_CHECKBOX, "Off"),
        )):
            widget = fitz.Widget()
            widget.field_name = label
            widget.field_type = field_type
            widget.rect = fitz.Rect(50, 70 + row * 25, 230, 90 + row * 25)
            annotation = page.add_widget(widget)
            field = page.load_widget(annotation.xref)
            field.field_value = value
            field.update()
        page.add_freetext_annot(fitz.Rect(30, 180, 270, 210), "Synthetic added text")
        pdf.save(path)


def test_fillable_pdf_recovers_typed_answers_and_checked_boxes(tmp_path):
    path = tmp_path / "form.pdf"
    _fillable_pdf(path)

    text = doc_text.extract_text(str(path))
    assert "Remarks: Synthetic typed answer" in text
    assert "Evidence attached: Checked" in text
    assert "Separate claim:" not in text
    assert "Added text: Synthetic added text" in text
    assert text.index("Synthetic typed answer") < text.index("Claim form instructions")
    assert decision_letter.extract_text(path.name, path.read_bytes()) == text


def test_xfa_dataset_is_read_when_preview_page_has_only_instructions(tmp_path):
    path = tmp_path / "xfa.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=500, height=500)
    datasets = DecodedStreamObject()
    datasets.set_data(b'''<xfa:datasets xmlns:xfa="http://www.xfa.org/schema/xfa-data/1.0/">
        <xfa:data><form><Remarks>XFA synthetic answer</Remarks><Selected>Yes</Selected><Empty/></form></xfa:data>
        </xfa:datasets>''')
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject({
        NameObject("/Fields"): ArrayObject(),
        NameObject("/XFA"): ArrayObject([TextStringObject("datasets"), writer._add_object(datasets)]),
    })
    writer.write(path)

    text = doc_text.extract_text(str(path))
    assert "Remarks: XFA synthetic answer" in text
    assert "Selected: Yes" in text
    assert "Empty:" not in text


def test_page_without_selectable_text_uses_ocr_in_mixed_pdf(tmp_path, monkeypatch):
    path = tmp_path / "mixed.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((50, 40), "Selectable first page")
        pdf.new_page()
        pdf.save(path)
    pages = []

    def ocr(page):
        pages.append(page.number)
        return "OCR page two"
    monkeypatch.setattr(doc_text, "_ocr_pdf_page", ocr)

    assert doc_text.extract_text(str(path)) == "Selectable first page\n\nOCR page two"
    assert pages == [1]


def test_previous_pdf_extraction_is_refreshed_when_opened_again(tmp_path):
    path = tmp_path / "form.pdf"
    _fillable_pdf(path)
    old_text = path.with_suffix(".pdf.txt")
    old_text.write_text("Claim form instructions")
    document = SimpleNamespace(storage_path=str(path), extracted_text_path=str(old_text))

    assert not doc_text.has_current_document_text(document)
    assert "Evidence attached: Checked" in doc_text.read_document_text(document)
