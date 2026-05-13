"""
NEET Diagram Review API — FastAPI Backend v1.2

FIXES in v1.2:
  - NEW: PDF text-search page mapping — searches for "31." pattern in PDF text
  - NEW: /api/pdf/{paper_id}/info returns total pages + full page map
  - NEW: /api/pdf/{paper_id}/pagemap debug endpoint
  - Each question gets estimated_pdf_page in the response
  - Page map built by scanning PDF text with PyMuPDF (reliable, not guessing)

FIXES in v1.1:
  - save_review: Sets ALL 6 zones every time (clears empty zones)
  - approve endpoint: Marks question as reviewed without URL changes
"""

import os
import io
import re
import json
import datetime
import base64
import uuid
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.staticfiles import StaticFiles
from fastapi.responses import StreamingResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from google.cloud import bigquery, storage

PROJECT = os.environ.get("GCP_PROJECT", "project-3639c8e1-b432-4a18-99f")
DATASET = "question_bank"
DIAGRAMS_BUCKET = f"{PROJECT}-diagrams"

app = FastAPI(title="NEET Diagram Review", version="1.2")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


def get_bq():
    return bigquery.Client(project=PROJECT)

def get_gcs():
    return storage.Client(project=PROJECT)

def parse_urls(url_str):
    if isinstance(url_str, list):
        return url_str
    if not url_str:
        return []
    try:
        parsed = json.loads(url_str)
        return parsed if isinstance(parsed, list) else []
    except:
        return []

def fname(url):
    return url.split("/")[-1] if url else ""


# ─────────────────────────────────────────────────────────
# PDF cache + page count
# ─────────────────────────────────────────────────────────

INPUT_PAPERS_BUCKET = f"{PROJECT}-input-papers"
_pdf_cache = {}


def _get_pdf_bytes(paper_id):
    if paper_id in _pdf_cache:
        return _pdf_cache[paper_id]
    bq = get_bq()
    rows = list(bq.query(f"""
        SELECT source_file FROM `{PROJECT}.{DATASET}.dim_papers`
        WHERE paper_id = '{paper_id}' LIMIT 1
    """).result())
    if not rows:
        return None
    source_file = rows[0].source_file
    blob = get_gcs().bucket(INPUT_PAPERS_BUCKET).blob(source_file)
    if not blob.exists():
        return None
    pdf_bytes = blob.download_as_bytes()
    _pdf_cache[paper_id] = pdf_bytes
    return pdf_bytes


def _get_total_pages(paper_id):
    try:
        import fitz
        pdf_bytes = _get_pdf_bytes(paper_id)
        if pdf_bytes:
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            n = len(doc)
            doc.close()
            return n
    except:
        pass
    return None


# ─────────────────────────────────────────────────────────
# PDF Text-Search Page Mapping
#
# Scans every page of the PDF for question number patterns:
#   "31." at the start of a line (NEET format)
#
# Returns {question_number_in_pdf: [list of pages]}
# e.g. {1: [3, 25, 47], 2: [3, 25, 47], ...}
#
# Multiple pages per number happen because NEET papers have
# 3 sections (Physics/Chemistry/Biology) that each restart
# numbering at 1.
#
# Cached per paper_id.
# ─────────────────────────────────────────────────────────

_pagemap_cache = {}


def build_pdf_page_map(paper_id):
    """
    Scan PDF text to find which page each question number appears on.

    NEET PDFs have question numbers like "31." or "131." at the start
    of lines. We look for the pattern:
      (line-start or whitespace) + digits + "." + (space or newline)

    Returns dict: {int(qnum): [list of 1-based pages]}
    """
    if paper_id in _pagemap_cache:
        return _pagemap_cache[paper_id]

    try:
        import fitz
    except ImportError:
        _pagemap_cache[paper_id] = {}
        return {}

    pdf_bytes = _get_pdf_bytes(paper_id)
    if not pdf_bytes:
        _pagemap_cache[paper_id] = {}
        return {}

    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        qnum_pages = {}

        for page_idx in range(len(doc)):
            page = doc[page_idx]
            text = page.get_text("text")
            page_num = page_idx + 1

            # Find "N." at line start — question number pattern
            # (?:^|\n) = start of string or newline
            # \s*       = optional leading whitespace
            # (\d{1,3}) = 1-3 digit number (capture)
            # \s*\.     = optional space then dot
            # (?:\s|$)  = followed by whitespace or end (not another digit like 3.14)
            matches = re.findall(r'(?:^|\n)\s*(\d{1,3})\s*\.(?:\s|$)', text)

            for m in matches:
                qn = int(m)
                if 1 <= qn <= 200:
                    if qn not in qnum_pages:
                        qnum_pages[qn] = []
                    if page_num not in qnum_pages[qn]:
                        qnum_pages[qn].append(page_num)

        doc.close()
        _pagemap_cache[paper_id] = qnum_pages
        return qnum_pages
    except Exception as e:
        print(f"Page map build error: {e}")
        _pagemap_cache[paper_id] = {}
        return {}


def resolve_page_for_question(q, section_info, pdf_page_map, total_pages=None):
    """
    Given a question dict, section info, and the PDF page map,
    determine the best PDF page for this question.

    Logic:
    1. Get pdf_question_number (what number this Q has in the PDF)
    2. Look it up in pdf_page_map → may get [page_a, page_b, page_c]
    3. Pick the right page based on section position:
       - If numbering restarts per section, there will be multiple hits
       - Physics = first occurrence, Chemistry = second, Biology = third
    4. Fallback: look at nearby question numbers (±1..3)
    5. Last resort: linear estimate
    """
    qn = q.get("question_number", 0)
    section = q.get("section", "")
    info = section_info.get(section, {})

    # What number does this question have in the PDF?
    if info.get("was_renumbered"):
        pdf_qn = qn - info["min"] + 1
    else:
        pdf_qn = qn

    section_order = {"Physics": 0, "Chemistry": 1, "Biology": 2}
    sec_idx = section_order.get(section, 0)

    def pick_page(pages):
        """From a list of pages where a question number appears,
        pick the one matching our section."""
        if not pages:
            return None
        if len(pages) == 1:
            return pages[0]
        pages_sorted = sorted(pages)
        idx = min(sec_idx, len(pages_sorted) - 1)
        return pages_sorted[idx]

    # Direct lookup
    pages = pdf_page_map.get(pdf_qn, [])
    result = pick_page(pages)
    if result:
        return result

    # Try nearby question numbers (±1, ±2, ±3)
    for offset in [1, -1, 2, -2, 3, -3]:
        nearby = pdf_page_map.get(pdf_qn + offset, [])
        result = pick_page(nearby)
        if result:
            return result

    # Final fallback: linear estimate
    tp = total_pages or 68
    return max(1, min(tp, round(qn / 200 * tp)))


# ─────────────────────────────────────────────────────────
# Validation Engine
# ─────────────────────────────────────────────────────────

def validate_question(q, all_questions=None):
    flags = []
    q_imgs = parse_urls(q.get("question_diagram_urls"))
    sol_imgs = parse_urls(q.get("solution_diagram_urls"))
    opt_imgs = {}
    for i in range(1, 5):
        opt_imgs[i] = parse_urls(q.get(f"option_{i}_diagram_urls"))
    all_imgs = q_imgs + sol_imgs
    for i in range(1, 5):
        all_imgs += opt_imgs[i]
    correct = q.get("correct_answer", "")
    q_num = q.get("question_number", 0)

    for i in range(1, 5):
        ot = str(q.get(f"option_{i}", "")).upper()
        if ("[DIAGRAM]" in ot or "[DIAGRAM " in ot) and len(opt_imgs[i]) == 0:
            sev = "critical" if str(i) == str(correct) else "warning"
            flags.append({"check": "diagram_text_no_image", "severity": sev, "zone": f"option_{i}",
                          "detail": f"Option {i} has [DIAGRAM] but 0 images", "score_impact": -30 if sev == "critical" else -15})

    qt = str(q.get("question_text", "")).upper()
    if ("[DIAGRAM]" in qt or "[DIAGRAM " in qt) and len(q_imgs) == 0:
        flags.append({"check": "diagram_text_no_image", "severity": "warning", "zone": "question",
                      "detail": "Question has [DIAGRAM] but 0 images", "score_impact": -10})

    empty_opts = sum(1 for i in range(1, 5) if len(opt_imgs[i]) == 0)
    if len(q_imgs) >= 4 and empty_opts >= 3:
        flags.append({"check": "question_zone_overloaded", "severity": "warning", "zone": "question",
                      "detail": f"{len(q_imgs)} imgs in question, {empty_opts}/4 options empty", "score_impact": -20})

    has_dt = any(("[DIAGRAM]" in str(q.get(f, "")).upper()) for f in ["question_text", "option_1", "option_2", "option_3", "option_4"])
    if not has_dt and not q.get("has_diagram") and len(all_imgs) > 0:
        flags.append({"check": "junk_image", "severity": "info", "zone": "all",
                      "detail": f"Text-only question has {len(all_imgs)} images", "score_impact": -5})

    if q.get("has_option_diagram") and all(len(opt_imgs[i]) == 0 for i in range(1, 5)):
        flags.append({"check": "gemini_flag_mismatch", "severity": "warning", "zone": "options",
                      "detail": "has_option_diagram=true but 0 option images", "score_impact": -15})
    if q.get("has_question_diagram") and len(q_imgs) == 0:
        flags.append({"check": "gemini_flag_mismatch", "severity": "info", "zone": "question",
                      "detail": "has_question_diagram=true but 0 question images", "score_impact": -5})

    for i in range(1, 5):
        if len(opt_imgs[i]) >= 3:
            flags.append({"check": "multi_image_single_option", "severity": "warning", "zone": f"option_{i}",
                          "detail": f"Option {i} has {len(opt_imgs[i])} images", "score_impact": -10})

    if correct in ["1", "2", "3", "4"]:
        ci = int(correct)
        ot = str(q.get(f"option_{ci}", "")).upper()
        if ("[DIAGRAM]" in ot or "[DIAGRAM " in ot) and len(opt_imgs[ci]) == 0:
            flags.append({"check": "correct_answer_no_diagram", "severity": "critical", "zone": f"option_{ci}",
                          "detail": f"CORRECT ANSWER (option {ci}) missing diagram", "score_impact": -40})

    if all_questions:
        my_files = set(fname(u) for u in all_imgs)
        for oq in all_questions:
            if oq.get("question_number") == q_num:
                continue
            oi = []
            for f in ["question_diagram_urls", "solution_diagram_urls",
                       "option_1_diagram_urls", "option_2_diagram_urls",
                       "option_3_diagram_urls", "option_4_diagram_urls"]:
                oi += parse_urls(oq.get(f))
            shared = my_files & set(fname(u) for u in oi)
            if shared:
                flags.append({"check": "cross_question_duplicate", "severity": "warning", "zone": "all",
                              "detail": f"Shares image with Q{oq.get('question_number')}", "score_impact": -10})

    if q.get("has_solution_diagram") and len(sol_imgs) == 0:
        flags.append({"check": "solution_diagram_missing", "severity": "info", "zone": "solution",
                      "detail": "has_solution_diagram=true but no solution image", "score_impact": -5})

    if q.get("section") in ("Chemistry", "Biology") and len(all_imgs) >= 2:
        flags.append({"check": "multi_image_needs_assignment", "severity": "warning", "zone": "all",
                      "detail": f"{len(all_imgs)} images extracted — verify zone assignments via dropdown",
                      "score_impact": -15})

    score = max(0, min(100, 100 + sum(f["score_impact"] for f in flags)))
    has_crit = any(f["severity"] == "critical" for f in flags)
    has_warn = any(f["severity"] == "warning" for f in flags)
    status = "critical" if has_crit else "needs_review" if has_warn else "minor_issues" if flags else "auto_approved"

    return {"flags": flags, "diagram_confidence": score, "review_status": status,
            "total_images": len(all_imgs), "option_images": {i: len(opt_imgs[i]) for i in range(1, 5)}}


def get_paper_section_offsets(bq, paper_id):
    rows = list(bq.query(f"""
        SELECT section,
               MIN(question_number) AS sec_min,
               COUNT(*)            AS sec_count
        FROM `{PROJECT}.{DATASET}.dim_questions`
        WHERE paper_id = '{paper_id}'
        GROUP BY section
        ORDER BY sec_min
    """).result())

    cumulative = 0
    info = {}
    for r in rows:
        sec = r.section or ""
        sec_min = r.sec_min or 0
        expected_min = cumulative + 1
        was_renumbered = (sec_min == expected_min) and (sec_min > 1)
        info[sec] = {"min": sec_min, "was_renumbered": was_renumbered}
        cumulative += (r.sec_count or 0)
    return info


def annotate_pdf_labels(questions, section_info):
    for q in questions:
        info = section_info.get(q.get("section", ""), {})
        qn = q.get("question_number", 0)
        if info.get("was_renumbered"):
            pdf_q = qn - info["min"] + 1
            q["pdf_question_number"] = pdf_q
            q["pdf_question_label"] = f"{q.get('section', '')} Q{pdf_q}"
        else:
            q["pdf_question_number"] = qn
            q["pdf_question_label"] = None
    return questions


# ─────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────

@app.get("/api/papers")
def list_papers():
    bq = get_bq()
    rows = [dict(r) for r in bq.query(f"""
        SELECT paper_id, source_file, year, exam_name, phase,
               total_questions, physics_count, chemistry_count,
               biology_count, status, processed_at
        FROM `{PROJECT}.{DATASET}.dim_papers`
        ORDER BY processed_at DESC
    """).result()]
    return {"papers": rows}


@app.get("/api/questions/{paper_id}")
def get_questions(paper_id: str, section: Optional[str] = None,
                  diagrams_only: bool = True, flagged_only: bool = False):
    bq = get_bq()
    where = [f"paper_id = '{paper_id}'"]
    if section:
        where.append(f"section = '{section}'")
    if diagrams_only:
        where.append("has_diagram = true")
    rows = [dict(r) for r in bq.query(f"""
        SELECT * FROM `{PROJECT}.{DATASET}.dim_questions`
        WHERE {' AND '.join(where)} ORDER BY question_number
    """).result()]
    for r in rows:
        for k, v in r.items():
            if isinstance(v, (datetime.date, datetime.datetime)):
                r[k] = v.isoformat()

    section_info = get_paper_section_offsets(bq, paper_id)
    annotate_pdf_labels(rows, section_info)

    # Build PDF page map via text search and annotate each question
    pdf_page_map = build_pdf_page_map(paper_id)
    total_pages = _get_total_pages(paper_id)

    for q in rows:
        q["estimated_pdf_page"] = resolve_page_for_question(
            q, section_info, pdf_page_map, total_pages
        )

    validated = []
    for q in rows:
        q["validation"] = validate_question(q, all_questions=rows)
        validated.append(q)
    validated.sort(key=lambda q: q["validation"]["diagram_confidence"])
    if flagged_only:
        validated = [q for q in validated if q["validation"]["review_status"] != "auto_approved"]
    stats = {
        "total": len(rows),
        "critical": sum(1 for q in validated if q["validation"]["review_status"] == "critical"),
        "needs_review": sum(1 for q in validated if q["validation"]["review_status"] == "needs_review"),
        "minor_issues": sum(1 for q in validated if q["validation"]["review_status"] == "minor_issues"),
        "auto_approved": sum(1 for q in validated if q["validation"]["review_status"] == "auto_approved"),
    }
    return {
        "questions": validated,
        "stats": stats,
        "paper_id": paper_id,
        "total_pages": total_pages,
    }


@app.get("/api/image")
def serve_image(path: str = Query(...)):
    if not path.startswith("gs://"):
        raise HTTPException(400, "Path must start with gs://")
    parts = path[5:].split("/", 1)
    if len(parts) != 2:
        raise HTTPException(400, "Invalid GCS path")
    bucket_name, blob_path = parts
    try:
        blob = get_gcs().bucket(bucket_name).blob(blob_path)
        if not blob.exists():
            raise HTTPException(404, f"Not found: {path}")
        ct = "image/jpeg" if blob_path.endswith((".jpg", ".jpeg")) else "image/png"
        return StreamingResponse(io.BytesIO(blob.download_as_bytes()), media_type=ct,
                                 headers={"Cache-Control": "public, max-age=3600"})
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


# ─────────────────────────────────────────────────────────
# Serve PDF
# ─────────────────────────────────────────────────────────

@app.get("/api/pdf/{paper_id}")
def serve_pdf(paper_id: str):
    bq = get_bq()
    try:
        rows = list(bq.query(f"""
            SELECT source_file FROM `{PROJECT}.{DATASET}.dim_papers`
            WHERE paper_id = '{paper_id}' LIMIT 1
        """).result())
    except Exception as e:
        raise HTTPException(500, f"BigQuery error: {str(e)}")

    if not rows:
        raise HTTPException(404, f"Paper not found: {paper_id}")

    source_file = rows[0].source_file
    if not source_file:
        raise HTTPException(404, "source_file missing in dim_papers")

    try:
        blob = get_gcs().bucket(INPUT_PAPERS_BUCKET).blob(source_file)
        if not blob.exists():
            raise HTTPException(404, f"PDF not found: gs://{INPUT_PAPERS_BUCKET}/{source_file}")
        return StreamingResponse(
            io.BytesIO(blob.download_as_bytes()),
            media_type="application/pdf",
            headers={
                "Cache-Control": "public, max-age=3600",
                "Content-Disposition": f'inline; filename="{source_file}"',
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"PDF fetch error: {str(e)}")


# ─────────────────────────────────────────────────────────
# Render clean PDF page image
# ─────────────────────────────────────────────────────────

@app.get("/api/pdf/{paper_id}/page/{page_num}")
def render_clean_page(paper_id: str, page_num: int, dpi: int = 150, clean: bool = True):
    try:
        import fitz
    except ImportError as e:
        raise HTTPException(500, f"PyMuPDF not installed: {e}")

    pdf_bytes = _get_pdf_bytes(paper_id)
    if not pdf_bytes:
        raise HTTPException(404, f"PDF not found for paper: {paper_id}")

    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        if page_num < 1 or page_num > len(doc):
            doc.close()
            raise HTTPException(400, f"Page {page_num} out of range (1-{len(doc)})")

        page = doc[page_num - 1]

        if clean:
            for img in page.get_images(full=True):
                xref = img[0]
                try:
                    bi = doc.extract_image(xref)
                    w, h = bi["width"], bi["height"]
                    if (w > 500 and h > 300) or (w > 800 and h < 100):
                        white_pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 1, 1), 1)
                        white_pix.clear_with(255)
                        page.replace_image(xref, pixmap=white_pix)
                except:
                    pass
            try:
                page.clean_contents()
            except:
                pass

        mat = fitz.Matrix(dpi / 72, dpi / 72)
        pix = page.get_pixmap(matrix=mat)
        png_bytes = pix.tobytes("png")
        doc.close()

        return StreamingResponse(
            io.BytesIO(png_bytes),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=3600"}
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Page render error: {str(e)}")


@app.get("/api/pdf/{paper_id}/page/{page_num}/debug")
def debug_page_images(paper_id: str, page_num: int):
    try:
        import fitz
    except ImportError:
        raise HTTPException(500, "PyMuPDF not installed")

    pdf_bytes = _get_pdf_bytes(paper_id)
    if not pdf_bytes:
        raise HTTPException(404, "PDF not found")

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    page = doc[page_num - 1]
    images = []
    for img in page.get_images(full=True):
        xref = img[0]
        try:
            bi = doc.extract_image(xref)
            w, h = bi["width"], bi["height"]
            rects = page.get_image_rects(xref)
            rect_info = [{"x0": r.x0, "y0": r.y0, "x1": r.x1, "y1": r.y1} for r in rects]
            is_watermark = (w > 500 and h > 300) or (w > 800 and h < 100)
            images.append({
                "xref": xref, "width": w, "height": h,
                "is_watermark": is_watermark,
                "rects": rect_info
            })
        except:
            pass
    doc.close()
    return {"page": page_num, "total_images": len(images), "images": images}


# ─────────────────────────────────────────────────────────
# PDF info + page map endpoints
# ─────────────────────────────────────────────────────────

@app.get("/api/pdf/{paper_id}/info")
def pdf_info(paper_id: str):
    """Return PDF metadata including total page count."""
    total_pages = _get_total_pages(paper_id)
    if total_pages is None:
        raise HTTPException(404, f"PDF not found for paper: {paper_id}")

    pdf_page_map = build_pdf_page_map(paper_id)
    flat_map = {str(qn): pages for qn, pages in pdf_page_map.items()}

    return {
        "paper_id": paper_id,
        "total_pages": total_pages,
        "page_map": flat_map,
        "questions_found": len(pdf_page_map),
    }


@app.get("/api/pdf/{paper_id}/pagemap")
def get_page_map(paper_id: str):
    """
    Debug endpoint: show per-page question numbers found via text search.
    Hit this to verify the regex is finding the right patterns.
    """
    pdf_page_map = build_pdf_page_map(paper_id)
    total_pages = _get_total_pages(paper_id)

    debug_pages = {}
    try:
        import fitz
        pdf_bytes = _get_pdf_bytes(paper_id)
        if pdf_bytes:
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            for page_idx in range(len(doc)):
                page = doc[page_idx]
                text = page.get_text("text")
                matches = re.findall(r'(?:^|\n)\s*(\d{1,3})\s*\.(?:\s|$)', text)
                qnums = sorted(set(int(m) for m in matches if 1 <= int(m) <= 200))
                if qnums:
                    debug_pages[str(page_idx + 1)] = qnums
            doc.close()
    except:
        pass

    return {
        "paper_id": paper_id,
        "total_pages": total_pages,
        "page_map": {str(k): v for k, v in pdf_page_map.items()},
        "pages_with_questions": debug_pages,
    }


@app.post("/api/validate/{paper_id}")
def run_validation(paper_id: str):
    bq = get_bq()
    rows = [dict(r) for r in bq.query(f"""
        SELECT * FROM `{PROJECT}.{DATASET}.dim_questions`
        WHERE paper_id = '{paper_id}' AND has_diagram = true ORDER BY question_number
    """).result()]
    results = [{"question_number": q["question_number"], "section": q["section"],
                **validate_question(q, all_questions=rows)} for q in rows]
    return {
        "paper_id": paper_id, "total_diagram_questions": len(rows),
        "critical": sum(1 for r in results if r["review_status"] == "critical"),
        "needs_review": sum(1 for r in results if r["review_status"] == "needs_review"),
        "auto_approved": sum(1 for r in results if r["review_status"] == "auto_approved"),
        "questions": results,
    }


# ─────────────────────────────────────────────────────────
# SAVE REVIEW
# ─────────────────────────────────────────────────────────

class ReviewSaveRequest(BaseModel):
    paper_id: str
    question_number: int
    zones: dict


@app.post("/api/review/save")
def save_review(req: ReviewSaveRequest):
    bq = get_bq()
    ALL_ZONES = ["question", "option_1", "option_2", "option_3", "option_4", "solution"]

    sets = []
    for zone in ALL_ZONES:
        urls = req.zones.get(zone, [])
        url_json = json.dumps(urls)
        first_url = urls[0] if urls else None

        if zone == "question":
            col = "question"
        elif zone == "solution":
            col = "solution"
        else:
            col = zone

        sets.append(f"{col}_diagram_urls = PARSE_JSON('{url_json}')")
        if first_url:
            safe_url = first_url.replace("'", "\\'")
            sets.append(f"{col}_diagram_url = '{safe_url}'")
        else:
            sets.append(f"{col}_diagram_url = NULL")

    sets.append("is_reviewed = true")

    sql = f"""
        UPDATE `{PROJECT}.{DATASET}.dim_questions`
        SET {', '.join(sets)}
        WHERE paper_id = '{req.paper_id}'
        AND question_number = {req.question_number}
    """

    try:
        bq.query(sql).result()
        return {
            "status": "ok",
            "question_number": req.question_number,
            "zones_saved": {z: len(req.zones.get(z, [])) for z in ALL_ZONES},
        }
    except Exception as e:
        raise HTTPException(500, f"BigQuery error: {str(e)}")


# ─────────────────────────────────────────────────────────
# APPROVE
# ─────────────────────────────────────────────────────────

class ApproveRequest(BaseModel):
    paper_id: str
    question_number: int


@app.post("/api/review/approve")
def approve_question(req: ApproveRequest):
    bq = get_bq()
    try:
        bq.query(f"""
            UPDATE `{PROJECT}.{DATASET}.dim_questions`
            SET is_reviewed = true
            WHERE paper_id = '{req.paper_id}'
            AND question_number = {req.question_number}
        """).result()
        return {"status": "ok", "question_number": req.question_number}
    except Exception as e:
        raise HTTPException(500, f"BigQuery error: {str(e)}")


# ─────────────────────────────────────────────────────────
# IMAGE UPLOAD
# ─────────────────────────────────────────────────────────

class ImageUploadRequest(BaseModel):
    paper_id: str
    question_number: int
    image_data: str
    filename: str = ""


@app.post("/api/image/upload")
def upload_image(req: ImageUploadRequest):
    try:
        img_data = req.image_data
        if "," in img_data:
            img_data = img_data.split(",", 1)[1]
        img_bytes = base64.b64decode(img_data)

        if len(img_bytes) < 100:
            raise HTTPException(400, "Image too small")

        try:
            from PIL import Image as PILImage
            img = PILImage.open(io.BytesIO(img_bytes)).convert("RGB")
            w, h = img.size
            MAX_W = 400
            if w > MAX_W:
                ratio = MAX_W / w
                img = img.resize((MAX_W, int(h * ratio)), PILImage.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="PNG", optimize=True)
            img_bytes = out.getvalue()
        except Exception as e:
            print(f"Image normalize skipped: {e}")

        if req.filename:
            fn = req.filename
        else:
            uid = uuid.uuid4().hex[:8]
            fn = f"q{req.question_number}_manual_crop_{uid}.png"

        gcs = get_gcs()
        blob_path = f"{req.paper_id}/{fn}"
        blob = gcs.bucket(DIAGRAMS_BUCKET).blob(blob_path)
        blob.upload_from_string(img_bytes, content_type="image/png")

        gcs_url = f"gs://{DIAGRAMS_BUCKET}/{blob_path}"

        return {
            "status": "ok",
            "gcs_url": gcs_url,
            "filename": fn,
            "size": len(img_bytes),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Upload error: {str(e)}")


@app.get("/api/stats/{paper_id}")
def get_stats(paper_id: str):
    bq = get_bq()
    rows = [dict(r) for r in bq.query(f"""
        SELECT section, COUNT(*) as total,
            SUM(CASE WHEN has_diagram THEN 1 ELSE 0 END) as with_diagrams,
            SUM(CASE WHEN is_reviewed THEN 1 ELSE 0 END) as reviewed,
            ROUND(AVG(confidence), 2) as avg_confidence
        FROM `{PROJECT}.{DATASET}.dim_questions`
        WHERE paper_id = '{paper_id}'
        GROUP BY section ORDER BY MIN(question_number)
    """).result()]
    return {"paper_id": paper_id, "sections": rows}


@app.get("/api/health")
def health():
    return {"status": "ok", "project": PROJECT, "version": "1.2"}


# ─────────────────────────────────────────────────────────
# Static frontend
# ─────────────────────────────────────────────────────────

import pathlib
static_dir = pathlib.Path(__file__).parent / "static"
if static_dir.exists():
    @app.get("/")
    def serve_index():
        return FileResponse(static_dir / "index.html")
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")