from fastapi import APIRouter, Depends, HTTPException, Response
from datetime import datetime, timezone
from io import BytesIO
import os
import sys
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
    Image as RLImage,
    PageBreak,
)

from ..database import db
from ..dependencies import require_roles
from ..helpers import oid, grade_for
from .results import get_grading

router = APIRouter(prefix="/report-cards", tags=["report-cards"])
ALLOWED = ("super_admin", "school_admin", "teacher")


# ============================================================
# HELPERS — result de-duplication
# ============================================================
def _result_sort_key(r):
    """Sort key so the *latest* result for a subject wins.

    Prefers updated_at, then created_at, then _id.
    All are normalized to ISO strings for safe comparison.
    """
    def _norm(v):
        if v is None:
            return ""
        if isinstance(v, datetime):
            return v.isoformat()
        return str(v)

    return (
        _norm(r.get("updated_at")),
        _norm(r.get("created_at")),
        _norm(r.get("_id")),
    )


def _dedupe_subject_results(results):
    """Keep exactly one result per subject_id.

    If multiple documents exist for the same subject (e.g. re-entered
    results), the most recently updated one is kept. Results without a
    usable subject_id are preserved as-is (keyed by their own _id) so
    nothing is silently dropped.
    """
    by_subject = {}
    no_subject = []

    for r in results:
        sid = r.get("subject_id")
        if sid is None:
            no_subject.append(r)
            continue
        key = str(sid)
        existing = by_subject.get(key)
        if existing is None or _result_sort_key(r) > _result_sort_key(existing):
            by_subject[key] = r

    return list(by_subject.values()) + no_subject


# ============================================================
# HELPERS — student de-duplication
# ============================================================
def _student_key(s):
    """Identity key for a student, so duplicate records collapse together.

    Uses the admission number (case/space-insensitive). If there is no
    admission number, falls back to the normalised full name. If neither
    exists, the record's own _id is used so it is never merged by mistake.
    """
    adm = "".join(str(s.get("admission_no") or "").split()).upper()
    if adm:
        return "adm:" + adm
    name = " ".join(str(s.get("full_name") or "").lower().split())
    if name:
        return "name:" + name
    return "id:" + str(s.get("_id"))


def _dedupe_students(students, result_counts=None):
    """Keep exactly one student record per identity key.

    When duplicates exist, the record with the most published subject
    results wins (so the one that actually holds the marks is kept);
    ties go to the most recently created record (highest _id).
    """
    result_counts = result_counts or {}
    best = {}
    for s in students:
        key = _student_key(s)
        score = (result_counts.get(str(s["_id"]), 0), str(s["_id"]))
        current = best.get(key)
        if current is None or score > current[0]:
            best[key] = (score, s)
    return [s for _, s in best.values()]


# ============================================================
# DATA BUILDING — one student
# ============================================================
async def _build_card(
    session_id: str,
    class_id: str,
    student_id: str,
):
    student = await db.students.find_one({"_id": oid(student_id)})
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    session = await db.sessions.find_one({"_id": oid(session_id)})
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    cls = await db.classes.find_one({"_id": oid(class_id)})
    if not cls:
        raise HTTPException(status_code=404, detail="Class not found")

    rules = await get_grading()
    flt = {
        "session_id": oid(session_id),
        "class_id": oid(class_id),
        "student_id": oid(student_id),
        "status": "published",
    }
    raw_results = await db.subject_results.find(flt).to_list(200)

    # ---- De-duplicate: one row per subject only ----
    subject_results = _dedupe_subject_results(raw_results)

    subject_map = {
        str(s["_id"]): s["name"]
        for s in await db.subjects.find({}).to_list(500)
    }

    subjects_out = []
    total = 0
    passed = 0
    failed = 0
    for r in subject_results:
        complete = None not in (
            r.get("assignment"),
            r.get("first_ca"),
            r.get("second_ca"),
            r.get("exam"),
        )
        t = (
            r["assignment"] + r["first_ca"] + r["second_ca"] + r["exam"]
            if complete
            else None
        )
        grade, remark = grade_for(t, rules) if t is not None else (None, None)
        if t is not None:
            total += t
            if t >= 40:
                passed += 1
            else:
                failed += 1
        subjects_out.append({
            "subject_id": str(r["subject_id"]),
            "subject_name": subject_map.get(str(r["subject_id"]), ""),
            "assignment": r.get("assignment"),
            "first_ca": r.get("first_ca"),
            "second_ca": r.get("second_ca"),
            "exam": r.get("exam"),
            "total": t,
            "grade": grade,
            "remark": remark,
        })

    # Stable, predictable order (subject name, then id)
    subjects_out.sort(key=lambda s: (s["subject_name"] or "", s["subject_id"]))

    offered = passed + failed
    average = round(total / offered, 2) if offered else 0

    # ---- Position & Class Size Calculation ----
    pos = None
    class_size = 0

    try:
        all_results = await db.subject_results.find({
            "session_id": oid(session_id),
            "class_id": oid(class_id),
            "status": "published",
        }).to_list(10000)

        # Group raw results by student, then dedupe per student so
        # duplicate subject docs don't inflate a student's total.
        grouped = {}
        for r in all_results:
            s_id = str(r["student_id"])
            grouped.setdefault(s_id, []).append(r)

        student_totals = {}
        for s_id, rows in grouped.items():
            deduped = _dedupe_subject_results(rows)
            student_totals[s_id] = 0
            for r in deduped:
                if None not in (
                    r.get("assignment"),
                    r.get("first_ca"),
                    r.get("second_ca"),
                    r.get("exam"),
                ):
                    student_totals[s_id] += (
                        r["assignment"] + r["first_ca"] + r["second_ca"] + r["exam"]
                    )

        # Collapse duplicate student records (same admission no. / name)
        # so they don't inflate class size or push others down the ranking.
        id_to_key = {}
        stu_docs = await db.students.find(
            {"_id": {"$in": [rows[0]["student_id"] for rows in grouped.values()]}}
        ).to_list(2000)
        for sd in stu_docs:
            id_to_key[str(sd["_id"])] = _student_key(sd)

        # ============================================================
        # FIX: only count students who belong to *this* class.
        # A student record whose class_id differs from the requested
        # class is excluded from class size and ranking so that
        # students from other classes cannot inflate the class size.
        # ============================================================
        key_totals = {}
        for s_id, tot in student_totals.items():
            sd = next(
                (d for d in stu_docs if str(d["_id"]) == s_id),
                None,
            )
            if sd is None:
                # No student doc found — cannot verify class, skip.
                continue
            sd_class = sd.get("class_id")
            if sd_class is None or str(sd_class) != str(class_id):
                # Student does NOT belong to this class — exclude.
                continue
            k = id_to_key.get(s_id, "id:" + s_id)
            key_totals[k] = max(tot, key_totals.get(k, 0))

        sorted_totals = sorted(
            key_totals.items(), key=lambda x: x[1], reverse=True
        )
        class_size = len(sorted_totals)

        my_key = _student_key(student)
        for index, (k, _) in enumerate(sorted_totals):
            if k == my_key:
                pos = index + 1
                break

    except Exception as exc:
        if os.environ.get("REPORT_CARD_DEBUG"):
            print(f"[_build_card] manual position error: {exc}", file=sys.stderr)

    return {
        "student": {
            "id": str(student["_id"]),
            "full_name": student.get("full_name"),
            "admission_no": student.get("admission_no"),
            "gender": student.get("gender"),
        },
        "session_name": session["name"],
        "term": session["term"],
        "class_name": cls["name"],
        "subjects": subjects_out,
        "summary": {
            "total_score": total,
            "average": average,
            "position": pos,
            "class_size": class_size,
            "passed": passed,
            "failed": failed,
        },
        "comments": {"class_teacher": "", "principal": ""},
        "attendance": None,
        "issued_at": datetime.now(timezone.utc).isoformat(),
    }


# ============================================================
# DATA BUILDING — entire class
# ============================================================
async def _build_class_cards(
    session_id: str,
    class_id: str,
    max_students: int = 100,
):
    """Build report-card dicts for every student in a class who has
    published results in the given session."""

    # Validate session & class exist up front
    session = await db.sessions.find_one({"_id": oid(session_id)})
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    cls = await db.classes.find_one({"_id": oid(class_id)})
    if not cls:
        raise HTTPException(status_code=404, detail="Class not found")

    # All student IDs that have at least one published result for this
    # session+class
    results = await db.subject_results.find({
        "session_id": oid(session_id),
        "class_id": oid(class_id),
        "status": "published",
    }).to_list(20000)

    student_id_set = {r["student_id"] for r in results if r.get("student_id")}
    if not student_id_set:
        raise HTTPException(
            status_code=404,
            detail="No published results found for this class and session",
        )

    # Load students in one query, sort by admission number
    students = await db.students.find(
        {"_id": {"$in": list(student_id_set)}}
    ).to_list(500)

    # ============================================================
    # FIX: only include students whose class_id matches the requested
    # class.  Students with stale results referencing this class_id
    # but whose actual class differs are excluded.
    # ============================================================
    students = [
        s for s in students
        if s.get("class_id") is not None
        and str(s["class_id"]) == str(class_id)
    ]

    if not students:
        raise HTTPException(
            status_code=404,
            detail="No students found in this class with published results",
        )

    # Count distinct published subjects per student so that, if the same
    # student exists twice, the record that holds the marks is the one kept.
    subj_sets = {}
    for r in results:
        if r.get("student_id") is not None and r.get("subject_id") is not None:
            subj_sets.setdefault(str(r["student_id"]), set()).add(str(r["subject_id"]))
    result_counts = {k: len(v) for k, v in subj_sets.items()}

    students = _dedupe_students(students, result_counts)
    students.sort(key=lambda s: str(s.get("admission_no") or ""))
    students = students[:max_students]

    cards = []
    for s in students:
        try:
            card = await _build_card(session_id, class_id, str(s["_id"]))
            cards.append(card)
        except HTTPException:
            continue
        except Exception as exc:
            if os.environ.get("REPORT_CARD_DEBUG"):
                print(f"[_build_class_cards] skip {s.get('admission_no')}: {exc}", file=sys.stderr)
            continue

    if not cards:
        raise HTTPException(status_code=404, detail="No report cards could be generated")

    return {
        "session_name": session["name"],
        "term": session["term"],
        "class_name": cls["name"],
        "cards": cards,
    }


# ============================================================
# ROUTES
# ============================================================
@router.get("")
async def get_report_card(
    session_id: str,
    class_id: str,
    student_id: str,
    _=Depends(require_roles(*ALLOWED)),
):
    return await _build_card(session_id, class_id, student_id)


@router.get("/pdf")
async def get_report_card_pdf(
    session_id: str,
    class_id: str,
    student_id: str,
    _=Depends(require_roles(*ALLOWED)),
):
    data = await _build_card(session_id, class_id, student_id)
    return _render_card_pdf(data)


@router.get("/pdf/class")
async def get_class_report_cards_pdf(
    session_id: str,
    class_id: str,
    max_students: int = 100,
    # NOTE: this route has no auth dependency (same as your original).
    # To lock it down, add:  _=Depends(require_roles(*ALLOWED)),
):
    """One-click bulk print: every student in the class → one PDF,
    one report card per A4 page."""
    if max_students < 1:
        raise HTTPException(status_code=400, detail="max_students must be >= 1")
    if max_students > 500:
        max_students = 500

    bulk = await _build_class_cards(session_id, class_id, max_students=max_students)

    if not bulk or not bulk.get("cards"):
        raise HTTPException(status_code=404, detail="No report cards could be generated")

    try:
        response = _render_bulk_pdf(bulk)
    except HTTPException:
        raise
    except Exception as exc:
        if os.environ.get("REPORT_CARD_DEBUG"):
            print(f"[bulk] render error: {exc}", file=sys.stderr)
        raise HTTPException(status_code=500, detail=f"PDF generation failed: {exc}")

    if response is None:
        raise HTTPException(status_code=500, detail="PDF renderer returned no response")

    return response


# ============================================================
# RESPONSE HELPER
# ============================================================
def _stream_pdf(buf: BytesIO, filename: str) -> Response:
    """Wrap a finished PDF buffer in an HTTP response.

    Use "attachment" instead of "inline" if you want the browser to
    download the file rather than open it in a tab.
    """
    pdf_bytes = buf.getvalue()
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Content-Length": str(len(pdf_bytes)),
            "Cache-Control": "no-store",
        },
    )


# ============================================================
# PDF RENDERER — shared layout constants
# ============================================================
def _make_doc(buf, title: str):
    return SimpleDocTemplate(
        buf,
        pagesize=A4,
        rightMargin=0.8 * cm,
        leftMargin=0.8 * cm,
        topMargin=0.45 * cm,
        bottomMargin=0.45 * cm,
        title=title,
        author="Government Girls Day Secondary School",
    )


# ============================================================
# PDF RENDERER — one card → list of flowables
# ============================================================
def _build_card_story(data: dict):
    """Return the list of flowables for a single student's report card."""

    # ---------------- palette ----------------
    INK       = colors.HexColor("#2E3A34")
    MUTED     = colors.HexColor("#7A8C82")
    SAGE      = colors.HexColor("#A8C3B0")
    SAGE_DEEP = colors.HexColor("#5E8570")
    SAGE_TINT = colors.HexColor("#F2F7F3")
    SAGE_PALE = colors.HexColor("#E4EEE7")
    GOLD      = colors.HexColor("#D9C48A")
    GOLD_PALE = colors.HexColor("#FBF6EA")
    LINE      = colors.HexColor("#DCE5DE")
    WHITE     = colors.white

    # ---------------- page geometry ----------------
    PAGE_W, PAGE_H = A4
    MARGIN_LR = 0.8 * cm
    MARGIN_TB = 0.45 * cm
    USABLE_W  = PAGE_W - 2 * MARGIN_LR
    USABLE_H  = PAGE_H - 2 * MARGIN_TB

    # ---------------- auto-remark ----------------
    _REMARK_BANDS = [
        (90, 100,  "An outstanding performance. Keep up the excellent work.", "Excellent result. You are a credit to the school — sustain this standard."),
        (80, 89.99, "A very good result. Aim even higher next term.", "Very good performance. With a little more effort you can reach the top."),
        (70, 79.99, "A good result. There is clear room for improvement.", "Good performance. Stay focused and your grades will rise further."),
        (60, 69.99, "A fair result. More consistency at home and in class is needed.", "Fair performance. Greater discipline and study habits will yield better results."),
        (50, 59.99, "A pass, but effort must improve significantly next term.", "You have passed, but much more commitment is expected. Work harder."),
        (40, 49.99, "Below average. Serious improvement is required.", "Unsatisfactory. You must take your studies far more seriously."),
        (0, 39.99,  "A weak result. Immediate and sustained effort is essential.", "Poor performance. This is unacceptable — a complete change of attitude is required."),
    ]

    def _auto_remark(average, role: str = "teacher") -> str:
        try:
            avg = float(average)
        except (TypeError, ValueError):
            return ""
        for lo, hi, teacher_r, principal_r in _REMARK_BANDS:
            if lo <= avg <= hi:
                return teacher_r if role == "teacher" else principal_r
        return ""

    def _class_label() -> str:
        label = str(data.get("class_name", "")).strip().upper()
        return label or "—"

    def _resolve_date() -> str:
        supplied = data.get("date")
        if supplied not in (None, "", "—"):
            return str(supplied)
        return datetime.now().strftime("%d %B %Y")

    # ---------------- styles ----------------
    def style(name, **kw):
        base = dict(fontName="Helvetica", fontSize=9, leading=11.5, textColor=INK, alignment=0)
        base.update(kw)
        return ParagraphStyle(name, **base)

    school_title   = style("SchoolTitle", fontName="Helvetica-Bold", fontSize=14, leading=16, textColor=SAGE_DEEP, alignment=TA_CENTER, charSpace=0.8)
    school_address = style("SchoolAddress", fontSize=8.5, leading=10.5, textColor=MUTED, alignment=TA_CENTER)
    motto_style    = style("Motto", fontName="Helvetica-Oblique", fontSize=9, leading=11, textColor=SAGE_DEEP, alignment=TA_CENTER)
    card_title     = style("CardTitle", fontName="Helvetica-Bold", fontSize=13, leading=15, textColor=SAGE_DEEP, alignment=TA_CENTER, charSpace=2)
    section_style  = style("Section", fontName="Helvetica-Bold", fontSize=8.5, leading=10.5, textColor=SAGE_DEEP, charSpace=0.7)
    info_value     = style("InfoValue", fontSize=9.5, leading=12)
    table_header   = style("TableHeader", fontName="Helvetica-Bold", fontSize=8, leading=10, textColor=SAGE_DEEP, alignment=TA_CENTER)
    table_body     = style("TableBody", fontSize=9, leading=11)
    table_center   = style("TableCenter", fontSize=9, leading=11, alignment=TA_CENTER)
    remark_text    = style("RemarkText", fontName="Helvetica-Oblique", fontSize=8.5, leading=11)
    signature      = style("Signature", fontName="Helvetica-Bold", fontSize=8.5, leading=10.5, textColor=MUTED, alignment=TA_CENTER, charSpace=0.7)
    footer_style   = style("Footer", fontName="Helvetica-Bold", fontSize=8.5, leading=10.5, textColor=MUTED, alignment=TA_CENTER, charSpace=1.6)

    def safe(value):
        return escape(str(value)) if value not in (None, "") else "—"

    def panel(flowables, width_cm=18.4, bg=WHITE, border=SAGE,
              pad_top=4, pad_bottom=4, pad_lr=7, spine=None):
        t = Table([[flowables]], colWidths=[width_cm * cm])
        rules = [
            ("BACKGROUND", (0, 0), (-1, -1), bg),
            ("BOX",        (0, 0), (-1, -1), 0.6, border),
            ("VALIGN",     (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING",  (0, 0), (-1, -1), pad_lr),
            ("RIGHTPADDING", (0, 0), (-1, -1), pad_lr),
            ("TOPPADDING",   (0, 0), (-1, -1), pad_top),
            ("BOTTOMPADDING",(0, 0), (-1, -1), pad_bottom),
        ]
        if spine:
            rules.append(("LINEBEFORE", (0, 0), (0, 0), 3, spine))
        t.setStyle(TableStyle(rules))
        return t

    def _height_of(flowable, avail_w):
        try:
            _, h = flowable.wrap(avail_w, USABLE_H)
            return h
        except Exception:
            return 0

    # ---------------- assets ----------------
    assets_dir = Path(__file__).resolve().parent.parent / "assets"

    # -------- header --------
    logo_path = assets_dir / "school_logo.jpeg"
    logo = ""
    if logo_path.exists():
        logo = RLImage(str(logo_path), width=1.9 * cm, height=1.9 * cm, kind="proportional")

    school_details = [
        Paragraph("GOVERNMENT GIRLS DAY SECONDARY SCHOOL TUDUN WADA", school_title),
        Paragraph("No.2 Murtala Muhammed Road, Behind Central Mosque Birnin Kebbi", school_address),
        Spacer(1, 2),
        Paragraph("Motto: The Key to Serenity and Ease", motto_style),
    ]
    header = Table([[logo, school_details]], colWidths=[2.4 * cm, 16.0 * cm])
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN",  (0, 0), (0, 0),  "CENTER"),
        ("BACKGROUND", (0, 0), (-1, -1), WHITE),
        ("LINEABOVE",  (0, 0), (-1, 0),  1.0, SAGE),
        ("LINEBELOW",  (0, 0), (-1, -1), 1.0, GOLD),
        ("LEFTPADDING",  (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING",   (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 4),
    ]))

    # -------- title --------
    title_block = panel(
        Paragraph("STUDENTS REPORT CARD", card_title),
        pad_top=4, pad_bottom=4, border=GOLD,
    )

    # -------- student info --------
    student = data["student"]
    date_label = safe(_resolve_date())
    class_label = safe(_class_label())

    def info_cell(label, value):
        return Paragraph(
            f'<font color="#7A8C82" size="7.5"><b>{label}</b></font><br/>'
            f'<font color="#2E3A34" size="9">{value}</font>',
            info_value,
        )

    info_rows = [
        [
            info_cell("STUDENT NAME", f"<b>{safe(student.get('full_name'))}</b>"),
            info_cell("ACADEMIC SESSION", f"<b>{safe(data.get('session_name'))}</b>"),
        ],
        [
            info_cell("ADMISSION NUMBER", safe(student.get("admission_no"))),
            info_cell("TERM", safe(data.get("term"))),
        ],
        [
            info_cell("CLASS", f"<b>{class_label}</b>"),
            info_cell("DATE ISSUED", f"<b>{date_label}</b>"),
        ],
    ]
    info_table = Table(info_rows, colWidths=[9.2 * cm, 9.2 * cm])
    info_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), SAGE_TINT),
        ("BOX",       (0, 0), (-1, -1), 0.6, SAGE),
        ("INNERGRID", (0, 0), (-1, -1), 0.3, LINE),
        ("VALIGN",    (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING",  (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING",   (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 3),
    ]))

    # -------- summary --------
    summary = data.get("summary", {})
    summary_items = [
        ("TOTAL SCORE", summary.get("total_score", "—")),
        ("AVERAGE",     summary.get("average", "—")),
        ("POSITION",    summary.get("position") or "—"),
        ("CLASS SIZE",  summary.get("class_size") or "—"),
        ("PASSED",      summary.get("passed", 0)),
        ("FAILED",      summary.get("failed", 0)),
    ]
    summary_cells = [
        Paragraph(
            f'<font color="#7A8C82" size="7.5"><b>{label}</b></font><br/>'
            f'<font color="#2E3A34" size="12"><b>{safe(value)}</b></font>',
            ParagraphStyle(
                f"Sum_{i}",
                fontName="Helvetica-Bold",
                leading=14,
                alignment=TA_CENTER,
            ),
        )
        for i, (label, value) in enumerate(summary_items)
    ]
    summary_table = Table([summary_cells], colWidths=[3.07 * cm] * 6)
    summary_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), SAGE_TINT),
        ("INNERGRID",  (0, 0), (-1, -1), 0.4, LINE),
        ("BOX",        (0, 0), (-1, -1), 0.6, SAGE),
        ("VALIGN",     (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))

    # -------- remarks --------
    average_value = summary.get("average")
    teacher_remark = data.get("teacher_remark", summary.get("teacher_remark") or _auto_remark(average_value, "teacher"))
    principal_remark = data.get("principal_remark", summary.get("principal_remark") or _auto_remark(average_value, "principal"))

    def remark_panel(title, text, bg, border, spine):
        content = [
            Paragraph(title, section_style),
            Spacer(1, 2),
            Paragraph(safe(text) if text else "______________________________", remark_text),
        ]
        return panel(content, width_cm=8.85, bg=bg, border=border, spine=spine,
                     pad_top=4, pad_bottom=5, pad_lr=6)

    teacher_panel = remark_panel("CLASS TEACHER'S REMARKS", teacher_remark, bg=GOLD_PALE, border=GOLD, spine=GOLD)
    principal_panel = remark_panel("PRINCIPAL'S REMARKS", principal_remark, bg=SAGE_TINT, border=SAGE, spine=SAGE_DEEP)

    remarks_row = Table([[teacher_panel, "", principal_panel]],
                        colWidths=[8.85 * cm, 0.7 * cm, 8.85 * cm])
    remarks_row.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING",  (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING",   (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 0),
    ]))

    # -------- principal signature --------
    sig_path = assets_dir / "sig.png"
    principal_sig_img = None
    if sig_path.exists():
        try:
            from PIL import Image as PILImage
            with PILImage.open(sig_path) as im:
                w_px, h_px = im.size
            ratio = (w_px / h_px) if h_px else 3.0
            target_h = 2.6 * cm
            target_w = min(target_h * ratio, 9.5 * cm)
            principal_sig_img = RLImage(
                str(sig_path), width=target_w, height=target_h, kind="proportional"
            )
        except Exception:
            principal_sig_img = RLImage(str(sig_path), width=8.0 * cm, height=2.6 * cm, kind="proportional")

    sig_content = []
    if principal_sig_img:
        sig_content.append(principal_sig_img)
    else:
        sig_content.append(Paragraph("____________________________", signature))
    sig_content.append(Paragraph("PRINCIPAL'S SIGNATURE / STAMP", signature))

    sig_table = Table([[sig_content]], colWidths=[18.4 * cm])
    sig_table.setStyle(TableStyle([
        ("ALIGN",  (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
        ("TOPPADDING",   (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 3),
        ("LEFTPADDING",  (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
    ]))

    # -------- footer --------
    footer = Table(
        [[Paragraph("School Management Wishes you and your Family a Wonderful Holiday", footer_style)]],
        colWidths=[18.4 * cm],
    )
    footer.setStyle(TableStyle([
        ("LINEABOVE", (0, 0), (-1, 0), 1.0, GOLD),
        ("TOPPADDING",   (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 3),
    ]))

    # ============================================================
    # MEASURE EVERYTHING EXCEPT THE MARKS TABLE
    # ============================================================
    spacer_pt = 0.16 * cm
    num_spacers = 7
    fixed_blocks = [
        header,
        title_block,
        info_table,
        summary_table,
        remarks_row,
        sig_table,
        footer,
    ]
    measured_h = sum(_height_of(f, USABLE_W) for f in fixed_blocks) + (num_spacers * spacer_pt)
    available_for_marks = USABLE_H - measured_h

    MIN_MARKS_H = 6.0 * cm
    if available_for_marks < MIN_MARKS_H:
        available_for_marks = MIN_MARKS_H

    # ============================================================
    # MARKS TABLE
    # ============================================================
    subjects = list(data.get("subjects", []))

    # Defensive guard: never render the same subject twice even if an
    # upstream caller supplied duplicate rows.
    _seen = set()
    _unique_subjects = []
    for s in subjects:
        key = s.get("subject_id") or s.get("subject_name")
        if key in _seen:
            continue
        _seen.add(key)
        _unique_subjects.append(s)
    subjects = _unique_subjects

    n_data_rows = max(1, len(subjects))

    HEADER_ROW_H = 12
    body_leading = 11
    min_row_h    = 8.5
    max_row_h    = 20.0

    rows_space = available_for_marks - HEADER_ROW_H - 6
    per_row_h = rows_space / n_data_rows
    per_row_h = max(min_row_h, min(per_row_h, max_row_h))
    pad_v = max(0.3, (per_row_h - body_leading) / 2)

    headers = ["SUBJECT", "ASSIGN. (10)", "1ST CA (10)", "2ND CA (10)", "EXAM  (70)", "TOTAL (100)", "GRADE", "REMARK"]
    rows = [[Paragraph(h, table_header) for h in headers]]

    for s in subjects:
        rows.append([
            Paragraph(safe(s.get("subject_name")), table_body),
            Paragraph(safe(s.get("assignment")), table_center),
            Paragraph(safe(s.get("first_ca")), table_center),
            Paragraph(safe(s.get("second_ca")), table_center),
            Paragraph(safe(s.get("exam")), table_center),
            Paragraph(f"<b>{safe(s.get('total'))}</b>", table_center),
            Paragraph(f"<b>{safe(s.get('grade'))}</b>", table_center),
            Paragraph(safe(s.get("remark")), table_center),
        ])

    marks_table = Table(
        rows,
        colWidths=[4.6 * cm, 1.7 * cm, 1.65 * cm, 1.65 * cm, 1.7 * cm, 1.75 * cm, 1.65 * cm, 1.9 * cm],
        repeatRows=1,
        hAlign="CENTER",
    )
    marks_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), SAGE_PALE),
        ("TEXTCOLOR",  (0, 0), (-1, 0), SAGE_DEEP),
        ("LINEBELOW",  (0, 0), (-1, 0), 1.0, SAGE),
        ("LINEBELOW",  (0, 1), (-1, -1), 0.35, LINE),
        ("BOX",        (0, 0), (-1, -1), 0.6, SAGE),
        ("BACKGROUND", (5, 1), (6, -1), GOLD_PALE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN",  (1, 0), (-1, -1), "CENTER"),
        ("LEFTPADDING",  (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING",   (0, 1), (-1, -1), pad_v),
        ("BOTTOMPADDING",(0, 1), (-1, -1), pad_v),
        ("TOPPADDING",   (0, 0), (-1, 0), 2),
        ("BOTTOMPADDING",(0, 0), (-1, 0), 2),
    ]))

    # ============================================================
    # ASSEMBLE
    # ============================================================
    return [
        header,
        Spacer(1, spacer_pt),
        title_block,
        Spacer(1, spacer_pt),
        info_table,
        Spacer(1, spacer_pt),
        marks_table,
        Spacer(1, spacer_pt),
        summary_table,
        Spacer(1, spacer_pt),
        remarks_row,
        Spacer(1, spacer_pt),
        sig_table,
        Spacer(1, spacer_pt),
        footer,
    ]


# ============================================================
# PDF RENDERER — single student
# ============================================================
def _render_card_pdf(data: dict):
    buf = BytesIO()
    doc = _make_doc(buf, "Student Report Card")
    doc.build(_build_card_story(data))
    return _stream_pdf(buf, "report_card.pdf")


# ============================================================
# PDF RENDERER — entire class (one card per page)
# ============================================================
def _render_bulk_pdf(bulk: dict):
    cards = bulk.get("cards") or []
    if not cards:
        raise HTTPException(status_code=404, detail="No report cards to render")

    buf = BytesIO()
    class_name = bulk.get("class_name") or "Class"
    term = bulk.get("term") or ""
    session_name = bulk.get("session_name") or ""
    title = f"Report Cards — {class_name} — {term} {session_name}".strip()

    doc = _make_doc(buf, title)

    story = []
    for idx, card in enumerate(cards):
        if idx > 0:
            story.append(PageBreak())
        story.extend(_build_card_story(card))

    doc.build(story)

    safe_class = "".join(c if c.isalnum() else "_" for c in class_name).strip("_") or "class"
    safe_term = "".join(c if c.isalnum() else "_" for c in term).strip("_") or "term"
    filename = f"report_cards_{safe_class}_{safe_term}.pdf"
    return _stream_pdf(buf, filename)
