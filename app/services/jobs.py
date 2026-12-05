import os
import tempfile
from app.extensions import SessionLocal
from app.models import Document
from app.services.evidence_classifier import classify
from app.services.doc_text import document_text_path, extract_text

def extract_document_text(document_id: int) -> None:
    db = SessionLocal()
    doc = db.get(Document, document_id)
    if not doc:
        return
    try:
        doc.status = "PROCESSING"
        db.commit()
        text = extract_text(doc.storage_path)
        legacy_path = doc.storage_path + ".txt"
        base = document_text_path(doc.storage_path)
        # Publish only complete extractions, even when two jobs read the same file.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.path.dirname(base) or ".", delete=False) as pending:
            try:
                pending.write(text)
                pending.close()
                os.replace(pending.name, base)
            finally:
                try:
                    os.unlink(pending.name)
                except FileNotFoundError:
                    pass
        doc.extracted_text_path = base
        if text.strip():
            doc.category = classify(doc.filename, doc.mime_type or "", text)
        doc.status = "READY"
        doc.error = ""
        db.commit()
        if base != legacy_path:
            try:
                os.unlink(legacy_path)
            except OSError:
                pass
    except Exception as e:
        db.rollback()
        doc.status = "FAILED"
        doc.error = str(e)
        db.commit()


def extract_many(document_ids: list) -> None:
    """Read several documents one after another (OCR is CPU and memory heavy; never run dozens at once)."""
    for did in document_ids:
        try:
            extract_document_text(did)
        except Exception:
            SessionLocal().rollback()
