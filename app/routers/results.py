from fastapi import APIRouter, Depends, HTTPException
from datetime import datetime, timezone
from bson import ObjectId
from ..database import db
from ..schemas import ApprovalAction, AssessmentSettings, ClassApprovalAction, GradingUpdate, SubjectDeleteAction, SubjectReturnAction
from ..dependencies import require_roles
from ..helpers import oid, audit, grade_for, competition_rank

router = APIRouter(prefix="/results", tags=["results"])
ALLOWED = ("super_admin", "school_admin", "teacher")
ADMIN_ROLES = ("super_admin", "school_admin")

DEFAULT_GRADING = [
    {"grade": "ABS", "min": 0, "max": 0, "remark": "Absent", "is_absent": True},
    {"grade": "A", "min": 70, "max": 100, "remark": "Excellent"},
    {"grade": "B", "min": 60, "max": 69, "remark": "Very Good"},
    {"grade": "C", "min": 50, "max": 59, "remark": "Good"},
    {"grade": "D", "min": 45, "max": 49, "remark": "Credit"},
    {"grade": "E", "min": 40, "max": 44, "remark": "Pass"},
    {"grade": "F", "min": 0, "max": 39, "remark": "Fail"},
]

DEFAULT_SETTINGS = {"assignment": 10, "first_ca": 10, "second_ca": 10, "exam": 70}


async def get_settings() -> dict:
    doc = await db.settings.find_one({"key": "assessment"})
    return {**DEFAULT_SETTINGS, **(doc.get("value") if doc else {})}


async def get_grading() -> list[dict]:
    doc = await db.settings.find_one({"key": "grading"})
    return doc.get("rules") if doc else DEFAULT_GRADING


@router.get("/settings")
async def read_settings(_=Depends(require_roles(*ALLOWED))):
    return await get_settings()


@router.put("/settings")
async def write_settings(payload: AssessmentSettings, actor=Depends(require_roles(*ADMIN_ROLES))):
    if payload.assignment + payload.first_ca + payload.second_ca + payload.exam != 100:
        raise HTTPException(status_code=400, detail="Assessment weights must sum to 100")
    await db.settings.update_one({"key": "assessment"}, {"$set": {"value": payload.model_dump()}}, upsert=True)
    await audit(db, actor, "settings.assessment", payload.model_dump())
    return {"ok": True}


@router.get("/grading")
async def read_grading(_=Depends(require_roles(*ALLOWED))):
    return await get_grading()


@router.put("/grading")
async def write_grading(payload: GradingUpdate, actor=Depends(require_roles(*ADMIN_ROLES))):
    await db.settings.update_one(
        {"key": "grading"}, {"$set": {"rules": [r.model_dump() for r in payload.rules]}}, upsert=True
    )
    await audit(db, actor, "settings.grading", {"count": len(payload.rules)})
    return {"ok": True}


async def _build_class_results(session_id: str, class_id: str, arm_id: str | None, include_unapproved: bool):
    rules = await get_grading()
    s_flt = {"status": "active", "class_id": oid(class_id)}
    if arm_id:
        s_flt["arm_id"] = oid(arm_id)
    students = await db.students.find(s_flt).sort("full_name", 1).to_list(1000)

    score_flt = {"session_id": oid(session_id), "class_id": oid(class_id)}
    if arm_id:
        score_flt["arm_id"] = oid(arm_id)
    scores = await db.subject_results.find(score_flt).to_list(5000)
    by_student: dict = {}
    for s in scores:
        by_student.setdefault(str(s["student_id"]), []).append(s)

    rows = []
    for stu in students:
        recs = by_student.get(str(stu["_id"]), [])
        # Missing components contribute zero to totals, while their cells are
        # rendered as ABS. Even an all-ABS subject counts in the denominator.
        totals = [sum(r.get(key) or 0 for key in ("assignment", "first_ca", "second_ca", "exam")) for r in recs]
        subject_statuses = [r.get("status", "draft") for r in recs]
        overall_status = "draft"
        if subject_statuses and all(s == "published" for s in subject_statuses):
            overall_status = "published"
        elif subject_statuses and all(s in ("submitted", "approved", "published") for s in subject_statuses):
            overall_status = "submitted"
        if include_unapproved and subject_statuses:
            overall_status = subject_statuses[0] if len(set(subject_statuses)) == 1 else "mixed"

        total = sum(totals)
        average = round(total / len(totals), 2) if totals else 0
        passed = sum(1 for t in totals if t >= 40)
        failed = len(totals) - passed
        rows.append({
            "student_id": str(stu["_id"]),
            "admission_no": stu["admission_no"],
            "full_name": stu["full_name"],
            "subjects_offered": len(recs),
            "total_score": total,
            "average": average,
            "passed": passed,
            "failed": failed,
            "status": overall_status,
            "incomplete": any(None in (r.get("assignment"), r.get("first_ca"), r.get("second_ca"), r.get("exam")) for r in recs),
        })

    # Partial scores are valid totals; only students with no scored subject
    # remain unranked.
    eligible = [r for r in rows if r["subjects_offered"] > 0]
    eligible_sorted = sorted(eligible, key=lambda r: r["total_score"], reverse=True)
    ranks = competition_rank([r["total_score"] for r in eligible_sorted])
    rank_map = {id(r): ranks[i] for i, r in enumerate(eligible_sorted)}
    for r in rows:
        r["position"] = rank_map.get(id(r))
    return rows


@router.get("/class")
async def class_results(
    session_id: str,
    class_id: str,
    arm_id: str | None = None,
    include_unapproved: bool = False,
    _=Depends(require_roles(*ALLOWED)),
):
    rows = await _build_class_results(session_id, class_id, arm_id, include_unapproved)
    return {"rows": rows}


@router.get("/submitted-subjects")
async def submitted_subjects(
    session_id: str,
    class_id: str,
    arm_id: str | None = None,
    _=Depends(require_roles(*ALLOWED)),
):
    """List all subjects with submitted, approved, or published scores for a class."""
    result_filter = {
        "session_id": oid(session_id),
        "class_id": oid(class_id),
        "status": {"$in": ["submitted", "approved", "published"]},
    }
    if arm_id:
        result_filter["arm_id"] = oid(arm_id)

    results = await db.subject_results.find(result_filter).to_list(10000)
    subject_ids = {r.get("subject_id") for r in results if r.get("subject_id")}
    student_ids = {r.get("student_id") for r in results if r.get("student_id")}
    subjects = await db.subjects.find({"_id": {"$in": list(subject_ids)}}).to_list(1000) if subject_ids else []
    students = await db.students.find({"_id": {"$in": list(student_ids)}}).to_list(5000) if student_ids else []
    subject_map = {str(s["_id"]): s for s in subjects}
    student_map = {str(s["_id"]): s for s in students}

    grouped = {}
    for result in results:
        subject_id = result.get("subject_id")
        if not subject_id:
            continue
        key = str(subject_id)
        grouped.setdefault(key, []).append(result)

    rows = []
    for subject_id, subject_results in grouped.items():
        subject = subject_map.get(subject_id, {})
        submitted_students = []
        for result in subject_results:
            student = student_map.get(str(result.get("student_id")), {})
            submitted_students.append({
                "student_id": str(result.get("student_id")),
                "full_name": student.get("full_name", "Unknown student"),
                "admission_no": student.get("admission_no", ""),
            })
        submitted_students.sort(key=lambda item: item["full_name"])
        rows.append({
            "subject_id": subject_id,
            "subject_name": subject.get("name", "Unknown subject"),
            "subject_code": subject.get("code"),
            "statuses": sorted({result.get("status") for result in subject_results if result.get("status")}),
            "submitted_count": len(submitted_students),
            "students": submitted_students,
        })

    rows.sort(key=lambda row: row["subject_name"].lower())
    return {"rows": rows, "total_subjects": len(rows), "total_submissions": len(results)}


@router.post("/approve")
async def approve(payload: ApprovalAction, actor=Depends(require_roles(*ADMIN_ROLES))):
    flt = {
        "session_id": oid(payload.session_id),
        "class_id": oid(payload.class_id),
        "student_id": oid(payload.student_id),
        "status": "submitted",
    }
    res = await db.subject_results.update_many(flt, {"$set": {"status": "approved", "approved_by": actor["_id"], "approved_at": datetime.now(timezone.utc)}})
    await audit(db, actor, "result.approve", {**payload.model_dump(), "count": res.modified_count})
    return {"ok": True, "count": res.modified_count}


@router.post("/return")
async def return_result(payload: ApprovalAction, actor=Depends(require_roles(*ADMIN_ROLES))):
    flt = {
        "session_id": oid(payload.session_id),
        "class_id": oid(payload.class_id),
        "student_id": oid(payload.student_id),
    }
    res = await db.subject_results.update_many(flt, {"$set": {"status": "draft", "returned_reason": payload.reason or "", "returned_at": datetime.now(timezone.utc)}})
    await audit(db, actor, "result.return", {**payload.model_dump(), "count": res.modified_count})
    return {"ok": True, "count": res.modified_count}


@router.post("/return-subject")
async def return_subject(payload: SubjectReturnAction, actor=Depends(require_roles(*ADMIN_ROLES))):
    flt = {
        "session_id": oid(payload.session_id),
        "class_id": oid(payload.class_id),
        "subject_id": oid(payload.subject_id),
        "status": "submitted",
    }
    if payload.arm_id:
        flt["arm_id"] = oid(payload.arm_id)
    res = await db.subject_results.update_many(
        flt,
        {"$set": {"status": "draft", "returned_reason": payload.reason or "", "returned_at": datetime.now(timezone.utc)}},
    )
    await audit(db, actor, "result.return_subject", {**payload.model_dump(), "count": res.modified_count})
    return {"ok": True, "count": res.modified_count}


@router.post("/delete-subject")
async def delete_subject(payload: SubjectDeleteAction, actor=Depends(require_roles(*ADMIN_ROLES))):
    """Remove a mistakenly assigned subject from one class and session.

    This removes both the class assignment and any score sheets for the
    selected class/session. The subject itself remains available globally.
    """
    result_filter = {
        "session_id": oid(payload.session_id),
        "class_id": oid(payload.class_id),
        "subject_id": oid(payload.subject_id),
    }
    assignment_filter = {
        "session_id": result_filter["session_id"],
        "class_id": result_filter["class_id"],
        "subject_id": result_filter["subject_id"],
    }
    if payload.arm_id:
        arm_id = oid(payload.arm_id)
        result_filter["arm_id"] = arm_id
        assignment_filter["arm_id"] = arm_id

    scores = await db.subject_results.delete_many(result_filter)
    assignments = await db.assignments.delete_many(assignment_filter)
    await audit(db, actor, "result.delete_subject", {
        **payload.model_dump(),
        "score_count": scores.deleted_count,
        "assignment_count": assignments.deleted_count,
    })
    return {
        "ok": True,
        "score_count": scores.deleted_count,
        "assignment_count": assignments.deleted_count,
    }


@router.post("/publish")
async def publish(payload: ApprovalAction, actor=Depends(require_roles(*ADMIN_ROLES))):
    flt = {
        "session_id": oid(payload.session_id),
        "class_id": oid(payload.class_id),
        "student_id": oid(payload.student_id),
        "status": "approved",
    }
    res = await db.subject_results.update_many(flt, {"$set": {"status": "published", "published_at": datetime.now(timezone.utc)}})
    await audit(db, actor, "result.publish", {**payload.model_dump(), "count": res.modified_count})
    return {"ok": True, "count": res.modified_count}


def _class_filter(payload: ClassApprovalAction) -> dict:
    flt = {"session_id": oid(payload.session_id), "class_id": oid(payload.class_id)}
    if payload.arm_id:
        flt["arm_id"] = oid(payload.arm_id)
    return flt


@router.post("/approve-class")
async def approve_class(payload: ClassApprovalAction, actor=Depends(require_roles(*ADMIN_ROLES))):
    flt = {**_class_filter(payload), "status": "submitted"}
    res = await db.subject_results.update_many(
        flt,
        {"$set": {"status": "approved", "approved_by": actor["_id"], "approved_at": datetime.now(timezone.utc)}},
    )
    await audit(db, actor, "result.approve_class", {**payload.model_dump(), "count": res.modified_count})
    return {"ok": True, "count": res.modified_count}


@router.post("/publish-class")
async def publish_class(payload: ClassApprovalAction, actor=Depends(require_roles(*ADMIN_ROLES))):
    flt = {**_class_filter(payload), "status": "approved"}
    res = await db.subject_results.update_many(
        flt,
        {"$set": {"status": "published", "published_at": datetime.now(timezone.utc)}},
    )
    await audit(db, actor, "result.publish_class", {**payload.model_dump(), "count": res.modified_count})
    return {"ok": True, "count": res.modified_count}


@router.post("/approve-publish-class")
async def approve_and_publish_class(payload: ClassApprovalAction, actor=Depends(require_roles(*ADMIN_ROLES))):
    base = _class_filter(payload)
    now = datetime.now(timezone.utc)
    approved = await db.subject_results.update_many(
        {**base, "status": "submitted"},
        {"$set": {"status": "approved", "approved_by": actor["_id"], "approved_at": now}},
    )
    published = await db.subject_results.update_many(
        {**base, "status": "approved"},
        {"$set": {"status": "published", "published_at": now}},
    )
    count = approved.modified_count + published.modified_count
    await audit(db, actor, "result.approve_publish_class", {**payload.model_dump(), "count": count})
    return {"ok": True, "count": count, "approved": approved.modified_count, "published": published.modified_count}
