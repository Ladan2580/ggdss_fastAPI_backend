from io import BytesIO
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends, HTTPException, Response
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Spacer, Table, TableStyle, Paragraph

from ..database import db
from ..dependencies import require_roles
from ..helpers import oid
from ..config import settings
from .report_cards import _dedupe_students, _dedupe_subject_results, _student_key

router = APIRouter(prefix="/analysis", tags=["analysis"])
ALLOWED = ("super_admin", "school_admin", "teacher")


def _safe(value) -> str:
    return escape(str(value)) if value not in (None, "") else "—"


async def _build_ca1b_data(session_id: str, class_id: str) -> dict:
    """Build one class report with batched reads.

    The position calculation intentionally mirrors report_cards._build_card:
    published, complete subject totals are grouped by deduplicated student,
    sorted descending, and assigned the same 1-based position.
    """
    session = await db.sessions.find_one({"_id": oid(session_id)})
    cls = await db.classes.find_one({"_id": oid(class_id)})
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    if not cls:
        raise HTTPException(status_code=404, detail="Class not found")

    results = await db.subject_results.find({
        "session_id": oid(session_id),
        "class_id": oid(class_id),
        "status": "published",
    }).to_list(20000)
    if not results:
        raise HTTPException(status_code=404, detail="No published report-card results found for this class and session")

    student_ids = {r.get("student_id") for r in results if r.get("student_id")}
    students = await db.students.find({
        "_id": {"$in": list(student_ids)},
        "class_id": oid(class_id),
        "status": "active",
    }).to_list(5000)
    if not students:
        raise HTTPException(status_code=404, detail="No active students found for this class and session")

    subject_docs = await db.subjects.find({}).to_list(1000)
    subject_map = {str(subject["_id"]): subject for subject in subject_docs}
    grouped = {}
    for result in results:
        grouped.setdefault(str(result.get("student_id")), []).append(result)

    result_counts = {
        student_id: len({str(r.get("subject_id")) for r in rows if r.get("subject_id")})
        for student_id, rows in grouped.items()
    }
    students = _dedupe_students(students, result_counts)
    students.sort(key=lambda student: str(student.get("admission_no") or ""))

    cards = []
    for student in students[:500]:
        student_results = _dedupe_subject_results(grouped.get(str(student["_id"]), []))
        subjects = []
        total = 0
        offered = 0
        for result in student_results:
            components = [result.get("assignment"), result.get("first_ca"), result.get("second_ca"), result.get("exam")]
            subject_total = sum(value or 0 for value in components) if any(value is not None for value in components) else None
            if subject_total is not None:
                total += subject_total
            offered += 1
            subject_id = str(result.get("subject_id"))
            subjects.append({
                "subject_id": subject_id,
                "subject_name": subject_map.get(subject_id, {}).get("name", ""),
                "total": subject_total,
            })
        subjects.sort(key=lambda subject: (subject["subject_name"], subject["subject_id"]))
        cards.append({
            "student": {
                "id": str(student["_id"]),
                "full_name": student.get("full_name", ""),
                "admission_no": student.get("admission_no", ""),
            },
            "subjects": subjects,
            "summary": {
                "total_score": total,
                "average": round(total / offered, 2) if offered else 0,
                "offered": offered,
                "position": None,
            },
        })

    totals = sorted(
        ((_student_key(student), card["summary"]["total_score"]) for student, card in zip(students[:500], cards)),
        key=lambda item: item[1],
        reverse=True,
    )
    position_map = {key: index + 1 for index, (key, _) in enumerate(totals)}
    for student, card in zip(students[:500], cards):
        card["summary"]["position"] = position_map.get(_student_key(student))

    return {
        "session_name": session["name"],
        "term": session["term"],
        "class_name": cls["name"],
        "cards": cards,
    }


def _pdf_response(buffer: BytesIO, class_name: str, session_name: str) -> Response:
    safe_class = "".join(ch if ch.isalnum() else "_" for ch in class_name).strip("_")
    safe_session = "".join(ch if ch.isalnum() else "_" for ch in session_name).strip("_")
    return Response(content=buffer.getvalue(), media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="CA_1B_{safe_class}_{safe_session}.pdf"',
        "Cache-Control": "no-store",
    })


def _build_pdf(data: dict) -> BytesIO:
    page_width, _ = landscape(A4)
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=8 * mm, leftMargin=8 * mm, topMargin=9 * mm, bottomMargin=9 * mm, title="CA 1B Assessment Report", author=settings.SCHOOL_NAME)
    styles = {
        "ministry": ParagraphStyle("ministry", fontName="Helvetica-Bold", fontSize=13, leading=16, alignment=TA_CENTER),
        "school": ParagraphStyle("school", fontName="Helvetica-Bold", fontSize=12, leading=15, alignment=TA_CENTER),
        "title": ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=11, leading=14, alignment=TA_CENTER),
        "info": ParagraphStyle("info", fontSize=8.5, leading=11, alignment=TA_CENTER),
        "body": ParagraphStyle("body", fontSize=6.5, leading=8),
        "body_center": ParagraphStyle("body_center", fontSize=6.5, leading=8, alignment=TA_CENTER),
    }
    cards = data["cards"]
    subject_map = {}
    for card in cards:
        for subject in card.get("subjects", []):
            subject_map[subject["subject_id"]] = subject.get("subject_name") or subject["subject_id"]
    subject_ids = sorted(subject_map, key=lambda key: subject_map[key].lower())
    rows = []
    for card in cards:
        scores = {subject["subject_id"]: subject.get("total") for subject in card.get("subjects", [])}
        summary = card["summary"]
        rows.append({"name": card["student"]["full_name"], "admission_no": card["student"]["admission_no"], "scores": scores, "total": summary["total_score"] if summary.get("offered") else "ABS", "average": summary["average"] if summary.get("offered") else "ABS", "position": summary["position"]})
    rows.sort(key=lambda row: (row["position"] or 999999, row["name"].lower()))

    story = [
        Paragraph(_safe(settings.SCHOOL_MINISTRY.upper()), styles["ministry"]),
        Paragraph(_safe(settings.SCHOOL_NAME.upper()), styles["school"]),
        Paragraph("CA 1B ASSESSMENT REPORT", styles["title"]),
        Paragraph(f"<b>CLASS:</b> {_safe(data['class_name']).upper()} &nbsp;&nbsp;|&nbsp;&nbsp; <b>SESSION:</b> {_safe(data['session_name'])} &nbsp;&nbsp;|&nbsp;&nbsp; <b>TERM:</b> {_safe(data['term'])}", styles["info"]),
        Spacer(1, 7),
    ]
    headers = ["No.", "Admission No.", "Student name"] + [subject_map[key] for key in subject_ids] + ["Total", "Avg.", "Pos."]
    table_data = [[Paragraph(_safe(value), styles["body_center"]) for value in headers]]
    for index, row in enumerate(rows, start=1):
        average = f"{float(row['average']):.2f}" if isinstance(row["average"], (int, float)) else row["average"]
        values = [index, row["admission_no"], row["name"]] + [row["scores"].get(key) if row["scores"].get(key) is not None else "ABS" for key in subject_ids] + [row["total"], average, row["position"] or "—"]
        table_data.append([Paragraph(_safe(value), styles["body"] if position == 2 else styles["body_center"]) for position, value in enumerate(values)])

    available_width = page_width - (16 * mm)
    fixed_width = (10 * mm) + (25 * mm) + (48 * mm) + (24 * mm) + (24 * mm) + (18 * mm)
    subject_width = (available_width - fixed_width) / max(len(subject_ids), 1)
    widths = [10 * mm, 25 * mm, 48 * mm] + [subject_width] * len(subject_ids) + [24 * mm, 24 * mm, 18 * mm]
    table = Table(table_data, colWidths=widths, repeatRows=1, hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E4EEE7")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#285A40")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#B8C9BD")),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("ALIGN", (2, 1), (2, -1), "LEFT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
    ]))
    story.extend([Paragraph("<b>STUDENT PERFORMANCE</b>", styles["body"]), table, Spacer(1, 12), Paragraph("<b>Class Teacher:</b> ________________________________ &nbsp;&nbsp;&nbsp;&nbsp; <b>Date:</b> __________________", styles["body"])])
    doc.build(story)
    buffer.seek(0)
    return buffer


@router.get("/ca1b/pdf")
async def download_ca1b_report(session_id: str, class_id: str, _=Depends(require_roles(*ALLOWED))):
    data = await _build_ca1b_data(session_id, class_id)
    return _pdf_response(_build_pdf(data), data["class_name"], data["session_name"])
