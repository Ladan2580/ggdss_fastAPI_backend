from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import HTMLResponse
from datetime import datetime, timezone
from io import BytesIO
import base64
import hashlib
import hmac
import os
import sys
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
    KeepInFrame,
    Image as RLImage,
)

from ..database import db
from ..dependencies import require_roles
from ..helpers import oid, grade_for
from .results import get_grading

router = APIRouter(prefix="/report-cards", tags=["report-cards"])
ALLOWED = ("super_admin", "school_admin", "teacher")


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
        # 1. Get all published results for the ENTIRE class (not just this student)
        all_results = await db.subject_results.find({
            "session_id": oid(session_id),
            "class_id": oid(class_id),
            "status": "published",
        }).to_list(10000)

        # 2. Group by student_id and calculate total scores
        student_totals = {}
        for r in all_results:
            s_id = str(r["student_id"])
            if s_id not in student_totals:
                student_totals[s_id] = 0
            
            # Sum only if all components exist
            if None not in (r.get("assignment"), r.get("first_ca"), r.get("second_ca"), r.get("exam")):
                student_totals[s_id] += (
                    r["assignment"] + r["first_ca"] + r["second_ca"] + r["exam"]
                )

        # 3. Sort students by total score descending
        sorted_totals = sorted(student_totals.items(), key=lambda x: x[1], reverse=True)
        
        # 4. Get the class size (number of students with results)
        class_size = len(sorted_totals)

        # 5. Find this student's position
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
        "session_id": str(session["_id"]),
        "class_id": str(cls["_id"]),
        "session_name": session["name"],
        "term": session["term"],
        "class_name": cls["name"],  # exactly as saved in DB (e.g. "JSS1A")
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
# QR VERIFICATION
# ------------------------------------------------------------
# The QR code holds a short link:  <VERIFY_BASE_URL>/report-cards/verify/<token>
#
# token = base64url( student_id | session_id | class_id | signature )
#   (the three ids as raw 12-byte values + a 12-byte HMAC signature)
#
# The signature is an HMAC over the ids AND the key results
# (total, average, position). When someone scans the code, the
# server rebuilds the card from the database and recomputes the
# signature. If the card was forged, edited, or the published
# results have since changed, the signature will not match.
#
# Required env vars:
#   REPORT_CARD_SECRET   long random string (keep private)
#   VERIFY_BASE_URL      public URL of this API, e.g. https://api.myschool.ng
# ============================================================
_SIG_BYTES = 12


def _secret() -> bytes:
    key = os.environ.get("REPORT_CARD_SECRET")
    if not key:
        raise HTTPException(status_code=500, detail="REPORT_CARD_SECRET is not configured")
    return key.encode()


def _sign(student_id: str, session_id: str, class_id: str, summary: dict) -> bytes:
    ids = bytes.fromhex(student_id) + bytes.fromhex(session_id) + bytes.fromhex(class_id)
    facts = f"{summary.get('total_score')}|{summary.get('average')}|{summary.get('position')}".encode()
    sig = hmac.new(_secret(), ids + facts, hashlib.sha256).digest()[:_SIG_BYTES]
    return ids + sig  # 36 id bytes + 12 signature bytes


def make_verification_token(data: dict) -> str:
    raw = _sign(data["student"]["id"], data["session_id"], data["class_id"], data["summary"])
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_token(token: str):
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        if len(raw) != 36 + _SIG_BYTES:
            return None
        return raw[:12].hex(), raw[12:24].hex(), raw[24:36].hex(), raw[36:]
    except Exception:
        return None


def verification_url(token: str) -> str:
    base = os.environ.get("VERIFY_BASE_URL", "http://localhost:8000").rstrip("/")
    return f"{base}/report-cards/verify/{token}"


def verification_code(token: str) -> str:
    """Short human-readable ID printed under the QR (e.g. 'A1B2-C3D4-E5F6')."""
    sig = _decode_token(token)[3].hex().upper()
    return "-".join(sig[i:i + 4] for i in range(0, 12, 4))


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


def _verify_page(ok: bool, title: str, message: str, rows=None) -> str:
    colour, bg = ("#2E7D4F", "#EAF5EE") if ok else ("#B3261E", "#FCECEA")
    icon = "&#10003;" if ok else "&#10007;"
    detail = "".join(
        f"<tr><td class='k'>{escape(k)}</td><td class='v'>{escape(str(v))}</td></tr>"
        for k, v in (rows or [])
    )
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Report Card Verification</title>
<style>
body{{font-family:Helvetica,Arial,sans-serif;background:#F2F7F3;margin:0;padding:24px;color:#2E3A34}}
.card{{max-width:440px;margin:0 auto;background:#fff;border:1px solid #DCE5DE;border-radius:12px;overflow:hidden}}
.top{{background:{bg};color:{colour};padding:22px;text-align:center}}
.icon{{font-size:40px;line-height:1}} h1{{font-size:18px;margin:8px 0 0}}
p{{padding:0 22px;color:#5b6b62;font-size:14px}}
table{{width:100%;border-collapse:collapse;margin:0 0 8px}}
td{{padding:10px 22px;border-top:1px solid #EEF2EF;font-size:14px}}
.k{{color:#7A8C82;width:42%}} .v{{font-weight:bold}}
.foot{{text-align:center;font-size:11px;color:#7A8C82;padding:12px}}
</style></head><body><div class="card">
<div class="top"><div class="icon">{icon}</div><h1>{escape(title)}</h1></div>
<p>{escape(message)}</p><table>{detail}</table>
<div class="foot">Government Girls Day Secondary School</div>
</div></body></html>"""


@router.get("/verify/{token}")
async def verify_report_card(token: str, format: str = "html"):
    """PUBLIC endpoint (no login) opened when someone scans the QR code."""
    result = {"valid": False, "reason": "Invalid verification code."}
    rows = None

    decoded = _decode_token(token)
    if decoded:
        student_id, session_id, class_id, sig = decoded
        try:
            data = await _build_card(session_id, class_id, student_id)
            expected = _sign(student_id, session_id, class_id, data["summary"])[36:]
            if hmac.compare_digest(sig, expected):
                s = data["summary"]
                rows = [
                    ("Student", data["student"].get("full_name") or "—"),
                    ("Admission No.", data["student"].get("admission_no") or "—"),
                    ("Class", data["class_name"]),
                    ("Session", data["session_name"]),
                    ("Term", data["term"]),
                    ("Average", s["average"]),
                    ("Position", f'{s["position"] or "—"} of {s["class_size"] or "—"}'),
                ]
                result = {"valid": True, "reason": "This report card is genuine.",
                          "details": dict(rows)}
            else:
                result["reason"] = ("The scores on this report card do not match the "
                                    "school's records. It may have been altered.")
        except HTTPException:
            result["reason"] = "No matching record was found for this code."

    if format == "json":
        return result
    html = _verify_page(
        result["valid"],
        "Verified" if result["valid"] else "Verification Failed",
        result["reason"],
        rows,
    )
    return HTMLResponse(html, status_code=200 if result["valid"] else 404)


# ============================================================
# PDF RENDERER
# ============================================================
def _render_card_pdf(data: dict):
    """Render a student report card as a single-page PDF."""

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

    # ---------------- auto-remark ----------------
    _REMARK_BANDS = [
        (90, 100, "An outstanding performance. Keep up the excellent work.", "Excellent result. You are a credit to the school — sustain this standard."),
        (80, 89.99, "A very good result. Aim even higher next term.", "Very good performance. With a little more effort you can reach the top."),
        (70, 79.99, "A good result. There is clear room for improvement.", "Good performance. Stay focused and your grades will rise further."),
        (60, 69.99, "A fair result. More consistency at home and in class is needed.", "Fair performance. Greater discipline and study habits will yield better results."),
        (50, 59.99, "A pass, but effort must improve significantly next term.", "You have passed, but much more commitment is expected. Work harder."),
        (40, 49.99, "Below average. Serious improvement is required.", "Unsatisfactory. You must take your studies far more seriously."),
        (0, 39.99, "A weak result. Immediate and sustained effort is essential.", "Poor performance. This is unacceptable — a complete change of attitude is required."),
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

    # ---------------- class label (exactly as in DB) ----------------
    def _class_label() -> str:
        label = str(data.get("class_name", "")).strip().upper()
        return label or "—"

    def _resolve_date() -> str:
        supplied = data.get("date")
        if supplied not in (None, "", "—"):
            return str(supplied)
        return datetime.now().strftime("%d %B %Y")

    # ---------------- document ----------------
    LM = RM = 1.0 * cm
    TM, BM = 0.5 * cm, 0.6 * cm
    PAGE_W, PAGE_H = A4
    FRAME_W = PAGE_W - LM - RM          # ~19 cm usable
    FRAME_H = PAGE_H - TM - BM

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        rightMargin=RM,
        leftMargin=LM,
        topMargin=TM,
        bottomMargin=BM,
        title="Student Report Card",
        author="Government Girls Day Secondary School",
    )
    story = []

    # ---- compactness: tighten rows automatically when there are many subjects ----
    n_subjects = len(data.get("subjects", []))
    if n_subjects <= 14:
        row_pad, body_pt, gap = 4, 9, 0.22 * cm
    elif n_subjects <= 18:
        row_pad, body_pt, gap = 3, 8.5, 0.18 * cm
    else:
        row_pad, body_pt, gap = 2, 8, 0.14 * cm

    # ---------------- styles ----------------
    def style(name, **kw):
        base = dict(fontName="Helvetica", fontSize=9, leading=12, textColor=INK, alignment=0)
        base.update(kw)
        return ParagraphStyle(name, **base)

    school_title   = style("SchoolTitle", fontName="Helvetica-Bold", fontSize=14, leading=16, textColor=SAGE_DEEP, alignment=TA_CENTER, charSpace=1)
    school_address = style("SchoolAddress", fontSize=8.5, leading=10, textColor=MUTED, alignment=TA_CENTER)
    motto_style    = style("Motto", fontName="Helvetica-Oblique", fontSize=9, leading=11, textColor=SAGE_DEEP, alignment=TA_CENTER)
    card_title     = style("CardTitle", fontName="Helvetica-Bold", fontSize=12.5, leading=15, textColor=SAGE_DEEP, alignment=TA_CENTER, charSpace=2.5)
    section_style  = style("Section", fontName="Helvetica-Bold", fontSize=8.5, leading=10, textColor=SAGE_DEEP, charSpace=1)
    info_value     = style("InfoValue", fontSize=9.5, leading=11.5)
    table_header   = style("TableHeader", fontName="Helvetica-Bold", fontSize=7.5, leading=9, textColor=SAGE_DEEP, alignment=TA_CENTER)
    table_body     = style("TableBody", fontSize=body_pt, leading=body_pt + 2)
    table_center   = style("TableCenter", fontSize=body_pt, leading=body_pt + 2, alignment=TA_CENTER)
    remark_text    = style("RemarkText", fontName="Helvetica-Oblique", fontSize=9, leading=11)
    verify_head    = style("VerifyHead", fontName="Helvetica-Bold", fontSize=8.5, leading=10, textColor=SAGE_DEEP, charSpace=1)
    verify_text    = style("VerifyText", fontSize=8, leading=10, textColor=INK)
    verify_small   = style("VerifySmall", fontSize=7, leading=8.5, textColor=MUTED)
    footer_style   = style("Footer", fontName="Helvetica-Bold", fontSize=8.5, leading=10, textColor=MUTED, alignment=TA_CENTER, charSpace=2.5)

    def safe(value):
        return escape(str(value)) if value not in (None, "") else "—"

    def panel(flowables, width=FRAME_W / cm, bg=WHITE, border=SAGE, pad_top=5, pad_bottom=5, pad_lr=10, spine=None):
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
        logo = RLImage(str(logo_path), width=1.9 * cm, height=1.9 * cm, kind="proportional")

    school_details = [
        Paragraph("GOVERNMENT GIRLS DAY SECONDARY SCHOOL", school_title),
        Paragraph("Tudun Wada, Birnin Kebbi, Kebbi State, Nigeria", school_address),
        Spacer(1, 2),
        Paragraph("Educating the Girl Child for a Brighter Future", motto_style),
    ]
    header = Table([[logo, school_details]], colWidths=[3.0 * cm, FRAME_W - 3.0 * cm])
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN",  (0, 0), (0, 0),  "CENTER"),
        ("BACKGROUND", (0, 0), (-1, -1), WHITE),
        ("LINEABOVE",  (0, 0), (-1, 0),  0.8, SAGE),
        ("LINEBELOW",  (0, 0), (-1, -1), 0.8, GOLD),
        ("LEFTPADDING",  (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING",   (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 4),
    ]))
    story += [header, Spacer(1, gap)]

    # ---------------- title ----------------
    story.append(panel(
        Paragraph("STUDENTS REPORT CARD", card_title),
        pad_top=5, pad_bottom=5, border=GOLD,
    ))
    story.append(Spacer(1, gap))

    # ---------------- student info (2 rows x 3 columns) ----------------
    student = data["student"]
    date_label = safe(_resolve_date())
    class_label = safe(_class_label())

    def info_cell(label, value):
        return Paragraph(
            f'<font color="#7A8C82" size="6.5"><b>{label}</b></font><br/>'
            f'<font color="#2E3A34" size="9">{value}</font>',
            info_value,
        )

    info_rows = [
        [
            info_cell("STUDENT NAME", f"<b>{safe(student.get('full_name'))}</b>"),
            info_cell("ADMISSION NUMBER", safe(student.get("admission_no"))),
            info_cell("CLASS", f"<b>{class_label}</b>"),
        ],
        [
            info_cell("ACADEMIC SESSION", f"<b>{safe(data.get('session_name'))}</b>"),
            info_cell("TERM", safe(data.get("term"))),
            info_cell("DATE ISSUED", f"<b>{date_label}</b>"),
        ],
    ]
    info_table = Table(info_rows, colWidths=[FRAME_W * 0.42, FRAME_W * 0.30, FRAME_W * 0.28])
    info_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), SAGE_TINT),
        ("BOX",       (0, 0), (-1, -1), 0.6, SAGE),
        ("INNERGRID", (0, 0), (-1, -1), 0.3, LINE),
        ("VALIGN",    (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING",  (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING",   (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 4),
    ]))
    story += [info_table, Spacer(1, gap)]

    # ---------------- marks table ----------------
    headers = ["SUBJECT", "ASSIGN. (10)", "1ST CA (10)", "2ND CA (10)", "EXAM  (70)", "TOTAL (100)", "GRADE", "REMARK"]
    rows = [[Paragraph(h, table_header) for h in headers]]
    for s in data.get("subjects", []):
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
        colWidths=[5.6 * cm, 1.9 * cm, 1.8 * cm, 1.8 * cm, 1.8 * cm, 1.9 * cm, 1.6 * cm, 2.6 * cm],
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
        ("LEFTPADDING",  (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING",   (0, 0), (-1, -1), row_pad),
        ("BOTTOMPADDING",(0, 0), (-1, -1), row_pad),
    ]))
    story += [marks_table, Spacer(1, gap)]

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
            f'<font color="#7A8C82" size="6.5"><b>{label}</b></font><br/>'
            f'<font color="#2E3A34" size="11.5"><b>{safe(value)}</b></font>',
            ParagraphStyle(
                f"Sum_{i}",
                fontName="Helvetica-Bold",
                leading=14,
                alignment=TA_CENTER,
            ),
        )
        for i, (label, value) in enumerate(summary_items)
    ]
    summary_table = Table([summary_cells], colWidths=[FRAME_W / 6] * 6)
    summary_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), SAGE_TINT),
        ("INNERGRID",  (0, 0), (-1, -1), 0.4, LINE),
        ("BOX",        (0, 0), (-1, -1), 0.6, SAGE),
        ("VALIGN",     (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story += [summary_table, Spacer(1, gap)]

    # ---------------- remarks ----------------
    average_value = summary.get("average")
    teacher_remark = data.get("teacher_remark", summary.get("teacher_remark") or _auto_remark(average_value, "teacher"))
    principal_remark = data.get("principal_remark", summary.get("principal_remark") or _auto_remark(average_value, "principal"))

    REMARK_W = (FRAME_W - 0.5 * cm) / 2

    def remark_panel(title, text, bg, border, spine):
        content = [
            Paragraph(title, section_style),
            Spacer(1, 3),
            Paragraph(safe(text) if text else "______________________________", remark_text),
        ]
        return panel(content, width=REMARK_W / cm, bg=bg, border=border, spine=spine, pad_top=6, pad_bottom=7, pad_lr=10)

    teacher_panel = remark_panel("CLASS TEACHER'S REMARKS", teacher_remark, bg=GOLD_PALE, border=GOLD, spine=GOLD)
    principal_panel = remark_panel("PRINCIPAL'S REMARKS", principal_remark, bg=SAGE_TINT, border=SAGE, spine=SAGE_DEEP)

    remarks_row = Table([[teacher_panel, "", principal_panel]], colWidths=[REMARK_W, 0.5 * cm, REMARK_W])
    remarks_row.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING",  (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING",   (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 0),
    ]))
    story += [remarks_row, Spacer(1, gap)]

    # ---------------- QR code + verification (replaces signatures) ----------------
    token = make_verification_token(data)
    url = verification_url(token)
    code = verification_code(token)

    QR_SIZE = 2.6 * cm
    qr = QrCodeWidget(url, barLevel="M", barBorder=0)
    x1, y1, x2, y2 = qr.getBounds()
    qr_drawing = Drawing(QR_SIZE, QR_SIZE, transform=[QR_SIZE / (x2 - x1), 0, 0, QR_SIZE / (y2 - y1), 0, 0])
    qr_drawing.add(qr)

    verify_info = [
        Paragraph("DOCUMENT VERIFICATION", verify_head),
        Spacer(1, 2),
        Paragraph(
            "Scan the QR code with a phone camera to confirm that this report card is "
            "genuine and was issued by the school. Any change to the scores will fail verification.",
            verify_text,
        ),
        Spacer(1, 3),
        Paragraph(f'<b>Verification ID:</b> <font name="Courier-Bold">{code}</font>', verify_text),
        Spacer(1, 1),
        Paragraph("This is a computer-generated document. No signature is required.", verify_small),
    ]

    verification = Table(
        [[qr_drawing, verify_info]],
        colWidths=[QR_SIZE + 0.7 * cm, FRAME_W - QR_SIZE - 0.7 * cm],
    )
    verification.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), WHITE),
        ("BOX",        (0, 0), (-1, -1), 0.6, GOLD),
        ("LINEAFTER",  (0, 0), (0, 0),   0.4, LINE),
        ("VALIGN",     (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN",      (0, 0), (0, 0),   "CENTER"),
        ("LEFTPADDING",  (0, 0), (0, 0), 8),
        ("RIGHTPADDING", (0, 0), (0, 0), 8),
        ("LEFTPADDING",  (1, 0), (1, 0), 12),
        ("RIGHTPADDING", (1, 0), (1, 0), 10),
        ("TOPPADDING",   (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 6),
    ]))
    story += [verification, Spacer(1, gap)]

    # ---------------- footer ----------------
    footer = Table(
        [[Paragraph("DISCIPLINE   ·   HARD WORK   ·   EXCELLENCE", footer_style)]],
        colWidths=[FRAME_W],
    )
    footer.setStyle(TableStyle([
        ("LINEABOVE", (0, 0), (-1, 0), 0.8, GOLD),
        ("TOPPADDING",   (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 2),
    ]))
    story.append(footer)

    # ---------------- build (guaranteed single page) ----------------
    # Safety net: if a student has an unusually long subject list, the whole
    # card is scaled down just enough to stay on one page instead of spilling.
    doc.build([KeepInFrame(FRAME_W, FRAME_H - 12, story, mode="shrink")])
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
