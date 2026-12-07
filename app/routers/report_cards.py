from fastapi import APIRouter, Depends, HTTPException, Response, Request
from datetime import datetime, timezone
from io import BytesIO
import hashlib
import hmac
import json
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
    KeepTogether,
)

import qrcode

from ..database import db
from ..dependencies import require_roles
from ..helpers import oid, grade_for
from .results import get_grading

router = APIRouter(prefix="/report-cards", tags=["report-cards"])
ALLOWED = ("super_admin", "school_admin", "teacher")

REPORT_CARD_SECRET = os.environ.get("REPORT_CARD_SECRET", "change-me-in-prod")


# ============================================================
# DATA BUILDING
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
    subject_results = await db.subject_results.find(flt).to_list(200)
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

        student_totals = {}
        for r in all_results:
            s_id = str(r["student_id"])
            if s_id not in student_totals:
                student_totals[s_id] = 0
            if None not in (r.get("assignment"), r.get("first_ca"), r.get("second_ca"), r.get("exam")):
                student_totals[s_id] += (
                    r["assignment"] + r["first_ca"] + r["second_ca"] + r["exam"]
                )

        sorted_totals = sorted(student_totals.items(), key=lambda x: x[1], reverse=True)
        class_size = len(sorted_totals)

        for index, (s_id, _) in enumerate(sorted_totals):
            if s_id == student_id:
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
        "session_id": session_id,
        "class_id": class_id,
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
# QR / VERIFICATION HELPERS
# ============================================================
def _make_verify_token(student_id: str, session_id: str, class_id: str) -> str:
    payload = {"s": student_id, "ss": session_id, "c": class_id}
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    sig = hmac.new(
        REPORT_CARD_SECRET.encode(), raw.encode(), hashlib.sha256
    ).hexdigest()[:16]
    return f"{raw}|{sig}"


def _build_qr_image(verify_url: str, size_cm: float = 2.2) -> RLImage:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=6,
        border=1,
    )
    qr.add_data(verify_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#2E3A34", back_color="white")
    buf = BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return RLImage(buf, width=size_cm * cm, height=size_cm * cm)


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
    request: Request,
    _=Depends(require_roles(*ALLOWED)),
):
    data = await _build_card(session_id, class_id, student_id)
    return _render_card_pdf(data, request=request)


@router.get("/verify/{token}")
async def verify_report_card(token: str):
    """Public endpoint the QR code points to."""
    try:
        raw, sig = token.rsplit("|", 1)
        expected = hmac.new(
            REPORT_CARD_SECRET.encode(), raw.encode(), hashlib.sha256
        ).hexdigest()[:16]
        if not hmac.compare_digest(sig, expected):
            raise ValueError("bad signature")
        payload = json.loads(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid verification token")

    student = await db.students.find_one({"_id": oid(payload["s"])})
    session = await db.sessions.find_one({"_id": oid(payload["ss"])})
    cls = await db.classes.find_one({"_id": oid(payload["c"])})
    if not (student and session and cls):
        raise HTTPException(status_code=404, detail="Record not found")

    return {
        "valid": True,
        "student_name": student.get("full_name"),
        "admission_no": student.get("admission_no"),
        "session": session.get("name"),
        "term": session.get("term"),
        "class": cls.get("name"),
        "verified_at": datetime.now(timezone.utc).isoformat(),
    }


# ============================================================
# PDF RENDERER (single A4 page, up to 15 subjects)
# ============================================================
def _render_card_pdf(data: dict, request: Request | None = None):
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

    # ---------------- auto-remark ----------------
    _REMARK_BANDS = [
        (90, 100,  "An outstanding performance. Keep up the excellent work.", "Excellent result. You are a credit to the school — sustain this standard."),
        (80, 89.99, "A very good result. Aim even higher next term.", "Very good performance. With a little more effort you can reach the top."),
        (70, 79.99, "A good result. There is clear room for improvement.", "Good performance. Stay focused and your grades will rise further."),
        (60, 69.99, "A fair result. More consistency at home and in class is needed.", "Fair performance. Greater discipline and study habits will yield better results."),
        (50, 59.99, "A pass, but effort must improve significantly next term.", "You have passed, but much more commitment is expected. Work harder."),
        (40, 49.99, "Below average. Serious improvement is required.", "Unsatisfactory. You must take your studies far more seriously."),
        (0,  39.99, "A weak result. Immediate and sustained effort is essential.", "Poor performance. This is unacceptable — a complete change of attitude is required."),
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

    # ---------------- document (compact margins) ----------------
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        rightMargin=0.8 * cm,
        leftMargin=0.8 * cm,
        topMargin=0.4 * cm,
        bottomMargin=0.4 * cm,
        title="Student Report Card",
        author="Government Girls Day Secondary School",
    )
    story = []

    # ---------------- styles (compact) ----------------
    def style(name, **kw):
        base = dict(fontName="Helvetica", fontSize=8, leading=9.5, textColor=INK, alignment=0)
        base.update(kw)
        return ParagraphStyle(name, **base)

    school_title   = style("SchoolTitle", fontName="Helvetica-Bold", fontSize=12, leading=14, textColor=SAGE_DEEP, alignment=TA_CENTER, charSpace=0.6)
    school_address = style("SchoolAddress", fontSize=7.5, leading=9, textColor=MUTED, alignment=TA_CENTER)
    motto_style    = style("Motto", fontName="Helvetica-Oblique", fontSize=8, leading=9.5, textColor=SAGE_DEEP, alignment=TA_CENTER)
    card_title     = style("CardTitle", fontName="Helvetica-Bold", fontSize=11, leading=13, textColor=SAGE_DEEP, alignment=TA_CENTER, charSpace=1.8)
    section_style  = style("Section", fontName="Helvetica-Bold", fontSize=7.5, leading=9, textColor=SAGE_DEEP, charSpace=0.6)
    info_value     = style("InfoValue", fontSize=8.5, leading=10)
    table_header   = style("TableHeader", fontName="Helvetica-Bold", fontSize=6.5, leading=8, textColor=SAGE_DEEP, alignment=TA_CENTER)
    table_body     = style("TableBody", fontSize=7.5, leading=9)
    table_center   = style("TableCenter", fontSize=7.5, leading=9, alignment=TA_CENTER)
    remark_text    = style("RemarkText", fontName="Helvetica-Oblique", fontSize=7.5, leading=9)
    footer_style   = style("Footer", fontName="Helvetica-Bold", fontSize=7.5, leading=9, textColor=MUTED, alignment=TA_CENTER, charSpace=1.8)
    caption_style  = style("Caption", fontSize=5.5, leading=7, textColor=MUTED, alignment=TA_CENTER)

    def safe(value):
        return escape(str(value)) if value not in (None, "") else "—"

    def panel(flowables, width=18.4, bg=WHITE, border=SAGE,
              pad_top=4, pad_bottom=4, pad_lr=6, spine=None):
        t = Table([[flowables]], colWidths=[width * cm])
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

    # ---------------- header ----------------
    logo_path = Path(__file__).resolve().parent.parent / "assets" / "school_logo.jpeg"
    logo = ""
    if logo_path.exists():
        logo = RLImage(str(logo_path), width=1.8 * cm, height=1.8 * cm, kind="proportional")

    school_details = [
        Paragraph("GOVERNMENT GIRLS DAY SECONDARY SCHOOL", school_title),
        Paragraph("Tudun Wada, Birnin Kebbi, Kebbi State, Nigeria", school_address),
        Spacer(1, 1),
        Paragraph("Educating the Girl Child for a Brighter Future", motto_style),
    ]
    header = Table([[logo, school_details]], colWidths=[2.3 * cm, 16.1 * cm])
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN",  (0, 0), (0, 0),  "CENTER"),
        ("BACKGROUND", (0, 0), (-1, -1), WHITE),
        ("LINEABOVE",  (0, 0), (-1, 0),  0.8, SAGE),
        ("LINEBELOW",  (0, 0), (-1, -1), 0.8, GOLD),
        ("LEFTPADDING",  (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING",   (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 4),
    ]))
    story += [header, Spacer(1, 0.18 * cm)]

    # ---------------- title ----------------
    story.append(panel(
        Paragraph("STUDENTS REPORT CARD", card_title),
        pad_top=4, pad_bottom=4, border=GOLD,
    ))
    story.append(Spacer(1, 0.18 * cm))

    # ---------------- student info ----------------
    student = data["student"]
    date_label = safe(_resolve_date())
    class_label = safe(_class_label())

    def info_cell(label, value):
        return Paragraph(
            f'<font color="#7A8C82" size="6"><b>{label}</b></font><br/>'
            f'<font color="#2E3A34" size="8">{value}</font>',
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
        ("TOPPADDING",   (0, 0), (-1, -1), 2.5),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 2.5),
    ]))
    story += [info_table, Spacer(1, 0.18 * cm)]

    # ---------------- marks table (compressed for 15 rows) ----------------
    headers = ["SUBJECT", "ASSIGN. (10)", "1ST CA (10)", "2ND CA (10)", "EXAM  (70)", "TOTAL (100)", "GRADE", "REMARK"]
    rows = [[Paragraph(h, table_header) for h in headers]]

    # Pad up to exactly 15 data rows so the layout is stable regardless of subject count
    MAX_ROWS = 15
    subjects = list(data.get("subjects", []))
    blank_rows = MAX_ROWS - len(subjects)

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
    for _ in range(max(0, blank_rows)):
        rows.append([Paragraph("", table_body)] + [Paragraph("", table_center)] * 7)

    marks_table = Table(
        rows,
        colWidths=[4.6 * cm, 1.7 * cm, 1.65 * cm, 1.65 * cm, 1.7 * cm, 1.75 * cm, 1.65 * cm, 1.9 * cm],
        repeatRows=1,
        hAlign="CENTER",
    )
    marks_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), SAGE_PALE),
        ("TEXTCOLOR",  (0, 0), (-1, 0), SAGE_DEEP),
        ("LINEBELOW",  (0, 0), (-1, 0), 0.9, SAGE),
        ("LINEBELOW",  (0, 1), (-1, -1), 0.3, LINE),
        ("BOX",        (0, 0), (-1, -1), 0.6, SAGE),
        ("BACKGROUND", (5, 1), (6, -1), GOLD_PALE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN",  (1, 0), (-1, -1), "CENTER"),
        ("LEFTPADDING",  (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING",   (0, 0), (-1, -1), 1.2),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 1.2),
    ]))
    story += [marks_table, Spacer(1, 0.18 * cm)]

    # ---------------- summary ----------------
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
            f'<font color="#7A8C82" size="6"><b>{label}</b></font><br/>'
            f'<font color="#2E3A34" size="10"><b>{safe(value)}</b></font>',
            ParagraphStyle(
                f"Sum_{i}",
                fontName="Helvetica-Bold",
                leading=12,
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
    story += [summary_table, Spacer(1, 0.18 * cm)]

    # ---------------- remarks ----------------
    average_value = summary.get("average")
    teacher_remark = data.get("teacher_remark", summary.get("teacher_remark") or _auto_remark(average_value, "teacher"))
    principal_remark = data.get("principal_remark", summary.get("principal_remark") or _auto_remark(average_value, "principal"))

    def remark_panel(title, text, bg, border, spine):
        content = [
            Paragraph(title, section_style),
            Spacer(1, 2),
            Paragraph(safe(text) if text else "______________________________", remark_text),
        ]
        return panel(content, width=8.85, bg=bg, border=border, spine=spine,
                     pad_top=3, pad_bottom=4, pad_lr=6)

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
    story += [remarks_row, Spacer(1, 0.18 * cm)]

    # ---------------- QR VERIFICATION (replaces signatures) ----------------
    student_id = student.get("id")
    session_id = data.get("session_id") or ""
    class_id = data.get("class_id") or ""
    if not session_id or not class_id:
        # Fallback: encode non-secret identity fields
        verify_payload = {
            "student": student.get("admission_no") or student_id,
            "session": data.get("session_name"),
            "class": data.get("class_name"),
        }
        verify_token = json.dumps(verify_payload, separators=(",", ":"))
    else:
        verify_token = _make_verify_token(student_id, session_id, class_id)

    base_url = ""
    if request is not None:
        base_url = str(request.base_url).rstrip("/")
    verify_url = f"{base_url}/report-cards/verify/{verify_token}"

    qr_img = _build_qr_image(verify_url, size_cm=2.0)

    qr_block = [
        Paragraph("SCAN TO VERIFY", section_style),
        Spacer(1, 2),
        qr_img,
        Spacer(1, 1),
        Paragraph(
            'Scan the QR code to confirm this report card online.',
            caption_style,
        ),
    ]

    verify_url_display = Paragraph(
        f'<font color="#7A8C82" size="5.5"><b>Verification URL:</b> '
        f'{escape(verify_url[:110])}</font>',
        ParagraphStyle("VerifyURL", fontName="Helvetica", fontSize=5.5,
                       leading=7, alignment=0),
    )

    qr_cell = panel(qr_block, width=3.8, bg=SAGE_TINT, border=SAGE,
                    spine=SAGE_DEEP, pad_top=4, pad_bottom=4, pad_lr=5)

    seal_block = [
        Paragraph("OFFICIAL SCHOOL SEAL", section_style),
        Spacer(1, 4),
        Paragraph(
            '<font color="#A8C3B0" size="16"><b>★</b></font>',
            ParagraphStyle("Seal", fontSize=16, alignment=TA_CENTER, leading=18),
        ),
        Spacer(1, 3),
        verify_url_display,
        Spacer(1, 2),
        Paragraph(
            f'<font color="#7A8C82" size="5.5">Issued: {escape(date_label)}</font>',
            ParagraphStyle("Issued", fontName="Helvetica", fontSize=5.5,
                           leading=7, alignment=0),
        ),
    ]
    seal_cell = panel(seal_block, width=13.8, bg=GOLD_PALE, border=GOLD,
                      pad_top=4, pad_bottom=4, pad_lr=6)

    qr_row = Table([[qr_cell, "", seal_cell]],
                   colWidths=[3.8 * cm, 0.7 * cm, 13.8 * cm])
    qr_row.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING",  (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING",   (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 0),
    ]))
    story += [KeepTogether(qr_row), Spacer(1, 0.15 * cm)]

    # ---------------- footer ----------------
    footer = Table(
        [[Paragraph("DISCIPLINE   ·   HARD WORK   ·   EXCELLENCE", footer_style)]],
        colWidths=[18.4 * cm],
    )
    footer.setStyle(TableStyle([
        ("LINEABOVE", (0, 0), (-1, 0), 0.8, GOLD),
        ("TOPPADDING",   (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 3),
    ]))
    story.append(footer)

    # ---------------- build ----------------
    doc.build(story)
    return _stream_pdf(buf, "report_card.pdf")


def _stream_pdf(buf, filename):
    return Response(
        content=buf.getvalue(),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0"
        },
    )
