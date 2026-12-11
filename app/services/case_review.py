"""AI case review (v2).

Reads every document in the client's file (running OCR first where needed), then asks
the model for a claim map: for each condition, which of the four things a VA claim
needs are in the record (diagnosis, in-service event, nexus, current severity), how
strong the evidence is, what's missing, and a prioritized action plan.

Runs in the background (see app.services.queue.enqueue); the page polls for status.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime

from flask import current_app

from app.extensions import SessionLocal
from app.models import AIRun, Client, ClientTask, Document, FormData
from app.services.case_stages import stage_label

MAX_DOC_CHARS = 9000        # per document
MAX_EVIDENCE_CHARS = 90000  # total across documents

REVIEW_PROMPT = """You are a senior VA disability claims reviewer working for a veteran-run claims support team.
You review a veteran's file and tell the team exactly where the claim stands and what to do next.

A VA service-connection claim needs four things for each condition:
- diagnosis: a current diagnosed disability (or, for presumptive conditions, the qualifying condition)
- in_service: an in-service event, injury, illness, or exposure (or qualifying service for a presumption)
- nexus: a medical link between the two (not needed when a presumption applies; say so)
- severity: current findings that map to the rating criteria in 38 CFR Part 4

Use ONLY the documents and profile provided. If something isn't in the record, mark it missing; never assume.
Quote short snippets (under 25 words) from the documents as evidence, naming the file.
Lead with the strongest specific, documented disability issues to consider for a VA claim.
Name the diagnosis as documented, including side and body part when known, and give a short claim wording.
For already service-connected issues, consider an increase only when there is evidence of worsening.
Identify prior denials separately for decision review. For secondary claims name the established primary disability and cite evidence of a link.
Put symptoms, suspected diagnoses, and unsupported claim paths under verify_first. Explain exactly what to verify next.
For example, reported shortness of breath alone belongs under verify_first with a respiratory evaluation as the next step.
Use the supplied Part 4 catalog to select the closest applicable rating entry for each documented issue. Match the condition and required findings, not just keywords. Leave the code empty if the records do not support a confident match.
Do not turn symptoms into a diagnosis or treat missing records as proof. Distinguish the issue wording a veteran can use from the rating entry VA may evaluate it under.
Use short sentences and everyday language. Put the evidence and next step before rating details.
For each claim_candidate, draft a short first-person statement the veteran can edit. Cover onset, how the condition changed, and concrete effects on daily activities or work when supported by the file. Include the link to service only as documented or reported, clearly distinguishing the veteran's recollection from a clinician's opinion. Use specific [confirm ...] placeholders for important missing facts. Never invent dates, symptoms, frequency, limitations, service events, or medical opinions. Leave the draft empty for verify_first.
Do not diagnose, do not guarantee outcomes, and do not give legal advice.
Write plain text values (no markdown).

Return STRICT JSON:
{
  "summary": "3-5 sentences: who the veteran is, what they're claiming, and the overall state of the file",
  "recommended_next_step": "the single most valuable thing to do next, specific and actionable",
  "conditions": [
    {
      "name": "condition as the VA would name it",
      "review_status": "claim_candidate | verify_first",
      "claim_wording": "short issue wording, or empty for verify_first",
      "narrative_draft": "two or three short first-person paragraphs with blank lines, or empty for verify_first",
      "narrative_sources": [{"doc_id": 123, "page": null, "quote": "exact short excerpt supporting a statement in the draft"}],
      "why_listed": "one sentence identifying the strongest evidence and its source",
      "next_step": "one concrete action to take for this issue",
      "diagnostic_code": "4-digit DC or empty string",
      "claim_type": "new | increase | secondary | presumptive | decision review | unclear",
      "secondary_to": "primary condition if secondary, else empty",
      "strength": 0-100,
      "elements": {
        "diagnosis":  {"status": "met | partial | missing", "evidence": "snippet + file, or what is missing"},
        "in_service": {"status": "met | partial | missing | not_needed", "evidence": "..."},
        "nexus":      {"status": "met | partial | missing | not_needed", "evidence": "..."},
        "severity":   {"status": "met | partial | missing", "evidence": "current findings relevant to rating"}
      },
      "supported_rating": "the rating percent the current evidence most supports, as a number, or null if unknown",
      "rating_reasoning": "which criteria the findings meet and what would be needed for the next level",
      "missing_evidence": ["specific documents or findings still needed"],
      "exam_tips": ["what the C&P exam or DBQ should document for this condition"]
    }
  ],
  "action_plan": [
    {"title": "short imperative", "why": "one sentence", "owner": "client | staff",
     "kind": "request_document | staff_task | client_step", "priority": "high | medium | low"}
  ],
  "gaps": ["file-wide gaps"],
  "conflicts": ["inconsistencies between documents, e.g. dates, diagnoses, statements"],
  "deadlines": ["any decision dates, appeal windows, exam dates found, with the date"],
  "presumptive": {
    "eligible": true or false,
    "conditions": [{"name": "", "category": "", "authority": "e.g. 38 CFR 3.317 or PACT Act", "claim_summary": ""}],
    "evidence_needed": [""],
    "disclaimer": ""
  },
  "documents_reviewed": ["file names actually used"]
}
"""


def _openai_json(system: str, user: str) -> str:
    from openai import OpenAI
    client = OpenAI(api_key=current_app.config["OPENAI_API_KEY"], timeout=120, max_retries=0)
    model = current_app.config.get("OPENAI_MODEL") or "gpt-4.1-mini"
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    try:
        resp = client.chat.completions.create(model=model, messages=msgs, response_format={"type": "json_object"})
    except Exception as exc:  # some models don't support response_format
        if "response_format" not in str(exc):
            raise
        resp = client.chat.completions.create(model=model, messages=msgs)
    return resp.choices[0].message.content or ""


def _parse_json(text: str) -> dict:
    text = (text or "").strip()
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise ValueError("The AI did not return valid JSON.")


def ensure_document_text(db, docs) -> int:
    """Run text extraction / OCR for documents that don't have text yet. Returns how many were read."""
    from app.services.doc_text import has_current_document_text
    from app.services.jobs import extract_document_text
    n = 0
    for d in docs:
        if has_current_document_text(d):
            continue
        if not d.storage_path or not os.path.exists(d.storage_path):
            continue
        extract_document_text(d.id)
        n += 1
    db.expire_all()
    return n


def _rating_catalog() -> dict:
    path = os.path.join(current_app.root_path, "..", "cfr_data", "rating_explorer.json")
    try:
        with open(path, encoding="utf-8") as f:
            return {entry["diagnostic_code"]: entry for entry in json.load(f)["conditions"]}
    except (OSError, ValueError, KeyError):
        return {}


def run_case_review(run_id: int) -> None:
    db = SessionLocal()
    run = db.get(AIRun, run_id)
    if not run:
        return
    try:
        if not current_app.config.get("OPENAI_API_KEY"):
            raise RuntimeError("AI isn't set up yet. Add OPENAI_API_KEY in Railway's Variables.")
        run.status = "READING"
        db.commit()
        client = db.get(Client, run.client_id)
        docs = db.query(Document).filter_by(org_id=run.org_id, client_id=run.client_id).order_by(Document.created_at.asc()).all()
        ensure_document_text(db, docs)
        docs = db.query(Document).filter_by(org_id=run.org_id, client_id=run.client_id).order_by(Document.created_at.asc()).all()

        run.status = "RUNNING"
        db.commit()

        blocks, used, total, unreadable = [], [], 0, []
        source_texts = {}
        for d in docs:
            text = ""
            if d.extracted_text_path and os.path.exists(d.extracted_text_path):
                with open(d.extracted_text_path, encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            if not text.strip():
                unreadable.append(d.filename)
                continue
            chunk = text[:MAX_DOC_CHARS]
            if total + len(chunk) > MAX_EVIDENCE_CHARS:
                chunk = chunk[: max(0, MAX_EVIDENCE_CHARS - total)]
            if not chunk:
                break
            blocks.append(f"=== FILE: {d.filename} (doc_id: {d.id}, category: {d.category or 'Uncategorized'}) ===\n{chunk}")
            source_texts[d.id] = (d.filename, chunk)
            used.append(d.filename)
            total += len(chunk)

        intake = {}
        fd = db.query(FormData).filter_by(org_id=run.org_id, client_id=run.client_id, form_key="INTAKE_V1").first()
        if fd and fd.data_json:
            try:
                raw = json.loads(fd.data_json)
                intake = {k: v for k, v in raw.items() if k not in ("ssn_full", "ssn_last4", "phone", "mailing_address1",
                                                                   "mailing_address2", "dob") and v}
            except Exception:
                intake = {}
        open_steps = [t.title for t in db.query(ClientTask).filter_by(client_id=run.client_id, is_completed=False).all()]
        profile = {
            "branch": client.service_branch, "service_entry": client.service_entry_date,
            "service_discharge": client.service_discharge_date, "current_combined_rating": client.va_rating_percent,
            "retirement_status": client.retirement_status, "case_stage": stage_label(client.status),
            "intake": intake, "already_requested_or_open_steps": open_steps,
            "unreadable_files": unreadable,
        }
        prompt = (f"VETERAN PROFILE (no identifiers):\n{json.dumps(profile, ensure_ascii=True)}\n\n"
                  f"DOCUMENTS ({len(used)} readable of {len(docs)}):\n" + ("\n\n".join(blocks) or "(no readable documents)"))
        catalog = _rating_catalog()
        catalog_text = "\n".join(f"{code}: {entry['condition']}" for code, entry in catalog.items())
        result = _parse_json(_openai_json(REVIEW_PROMPT + "\nVA RATING CATALOG:\n" + catalog_text, prompt))

        # Attach the official criteria for each identified diagnostic code (server-side, never AI-written).
        for cnd in result.get("conditions") or []:
            sources = []
            for citation in cnd.get("narrative_sources") or []:
                if not isinstance(citation, dict) or type(citation.get("doc_id")) is not int:
                    continue
                doc_id = citation["doc_id"]
                if doc_id not in source_texts:
                    continue
                filename, excerpt = source_texts[doc_id]
                quote = " ".join(str(citation.get("quote") or "").split())
                if not quote or len(quote.split()) > 25 or quote.casefold() not in " ".join(excerpt.split()).casefold():
                    continue
                page = citation.get("page")
                matches = list(re.finditer(r"^Page ([0-9]+|unknown) (?:body text|form answers):[ \t]*$", excerpt, re.M))
                verified_page = any(
                    type(page) is int and str(page) == marker[1] and
                    quote.casefold() in " ".join(excerpt[marker.end():matches[i+1].start() if i+1 < len(matches) else len(excerpt)].split()).casefold()
                    for i, marker in enumerate(matches)
                )
                sources.append({"doc_id": doc_id, "filename": filename, "page": page if verified_page else None, "quote": quote})
            cnd["narrative_sources"] = sources
            dc = str(cnd.get("diagnostic_code") or "").strip()
            entry = catalog.get(dc)
            criteria = entry.get("criteria", [])[:12] if entry else []
            cnd["diagnostic_code"] = dc if entry else ""
            cnd["rating_entry"] = entry["condition"] if entry else ""
            cnd["cfr_section"] = entry.get("cfr_section", "") if entry else ""
            cnd["criteria"] = criteria
            if not criteria:
                cnd["supported_rating"] = None
                cnd["rating_reasoning"] = ""
            if cnd.get("review_status") != "claim_candidate" or not cnd.get("claim_wording") or cnd.get("claim_type") == "unclear":
                cnd["review_status"] = "verify_first"
                cnd["claim_wording"] = ""
                cnd["narrative_draft"] = ""
                cnd["supported_rating"] = None
            try:
                cnd["strength"] = max(0, min(100, int(cnd.get("strength") or 0)))
            except (TypeError, ValueError):
                cnd["strength"] = 0
        result["conditions"] = sorted(result.get("conditions") or [], key=lambda c: c["review_status"] != "claim_candidate")
        result["schema"] = 2
        result["documents_reviewed"] = used
        result["unreadable_files"] = unreadable
        result["document_count"] = len(docs)
        run.result_json = json.dumps(result, indent=1)
        run.status = "COMPLETED"
        run.error = ""
        run.completed_at = datetime.utcnow()
        db.commit()
        try:
            from app.services.notify import notify_user
            notify_user(run.requested_by_user_id, f"AI case review ready: {client.display_name()}",
                        result.get("recommended_next_step", "")[:240], f"/ai/client/{client.id}", kind="ai")
        except Exception:
            pass
    except Exception as exc:
        db.rollback()
        run = db.get(AIRun, run_id)
        if run:
            run.status = "FAILED"
            run.error = str(exc)[:2000]
            run.completed_at = datetime.utcnow()
            db.commit()
