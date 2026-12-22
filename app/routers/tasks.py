from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.models import AdminUser, AttendanceLog, DailyTask, Employee
from app.routers.requests import _authenticate_bound_device, _get_subordinate_ids, _iso_utc
from app.schemas import (
    AdminDailyTaskReview,
    DeviceSessionRequest,
    EmployeeDailyTaskCreate,
    EmployeeDailyTaskQuery,
    EmployeeDailyTaskUpdate,
    ManagerDailyTaskReview,
)
from app.security.auth import require_admin
from app.security.rate_limiter import limit_requests
from app.settings_store import get_runtime_settings

router = APIRouter(tags=["Daily Tasks (المهام اليومية)"])

STATUS_LABELS_AR = {
    "COMPLETED": "مكتملة",
    "IN_PROGRESS": "قيد التنفيذ",
    "POSTPONED": "مؤجلة",
}


def _get_company_today(db: Session) -> tuple[str, int]:
    rt = get_runtime_settings(db)
    tz_offset = int(rt.get("TIMEZONE_OFFSET_HOURS", 2))
    local_now = datetime.now(timezone.utc) + timedelta(hours=tz_offset)
    return local_now.strftime("%Y-%m-%d"), tz_offset


def _parse_time_range(from_time: str, to_time: str) -> int:
    try:
        h1, m1 = [int(x) for x in from_time.split(":")]
        h2, m2 = [int(x) for x in to_time.split(":")]
    except Exception:
        raise HTTPException(status_code=400, detail="صيغة الوقت غير صحيحة (المطلوب HH:MM).")
    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59):
        raise HTTPException(status_code=400, detail="قيمة الوقت غير صالحة (يجب أن تكون بين 00:00 و 23:59).")
    mins = (h2 * 60 + m2) - (h1 * 60 + m1)
    if mins <= 0:
        raise HTTPException(status_code=400, detail="وقت النهاية يجب أن يكون بعد وقت البداية.")
    if mins > 960:
        raise HTTPException(status_code=400, detail="مدة المهمة الواحدة لا يمكن أن تتجاوز 16 ساعة.")
    return mins


def _serialize_task(t: DailyTask, tz_offset: int = 2) -> dict:
    emp = t.employee
    created_local = None
    if t.created_at:
        ts_utc = t.created_at.replace(tzinfo=timezone.utc) if t.created_at.tzinfo is None else t.created_at
        created_local = (ts_utc + timedelta(hours=tz_offset)).strftime("%Y-%m-%d %H:%M")
    return {
        "id": t.id,
        "employee_id": t.employee_id,
        "employee_code": emp.employee_code if emp else "",
        "employee_name": emp.full_name if emp else "غير معروف",
        "employee_department": (emp.department or "العام") if emp else "العام",
        "manager_id": emp.manager_id if emp else None,
        "task_date": t.task_date,
        "from_time": t.from_time,
        "to_time": t.to_time,
        "duration_minutes": int(t.duration_minutes or 0),
        "title": t.title,
        "details": t.details,
        "status": t.status,
        "status_ar": STATUS_LABELS_AR.get(t.status, t.status),
        "manager_rating": t.manager_rating,
        "manager_comment": t.manager_comment,
        "reviewed_by": t.reviewed_by,
        "reviewed_by_role": t.reviewed_by_role,
        "reviewed_at": _iso_utc(t.reviewed_at),
        "created_at": _iso_utc(t.created_at),
        "created_at_local": created_local,
        "updated_at": _iso_utc(t.updated_at),
    }


def _get_checked_in_employee_ids_for_date(db: Session, target_date: str, tz_offset: int) -> set[str]:
    """Returns IDs of employees who have an APPROVED CHECK_IN on target_date (company local time)."""
    day_start_local = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    day_start_utc = (day_start_local - timedelta(hours=tz_offset)).replace(tzinfo=None)
    day_end_utc = day_start_utc + timedelta(days=1)

    rows = (
        db.query(AttendanceLog.employee_id)
        .filter(
            AttendanceLog.punch_type == "CHECK_IN",
            AttendanceLog.status == "APPROVED",
            AttendanceLog.server_timestamp >= day_start_utc,
            AttendanceLog.server_timestamp < day_end_utc,
        )
        .distinct()
        .all()
    )
    return {r[0] for r in rows}


# ==============================================================================
# EMPLOYEE ENDPOINTS (Authenticated via bound hardware device)
# ==============================================================================

@router.post("/api/v1/tasks/create", dependencies=[Depends(limit_requests("tasks_create", 30, 60))])
def create_daily_task(req: EmployeeDailyTaskCreate, db: Session = Depends(get_db)):
    emp = _authenticate_bound_device(db, req.device_fingerprint, req.device_token)
    today_str, tz_offset = _get_company_today(db)
    duration_minutes = _parse_time_range(req.from_time, req.to_time)

    title = req.title.strip()
    if len(title) < 2:
        raise HTTPException(status_code=400, detail="يرجى كتابة عنوان أو وصف مختصر للمهمة.")

    task = DailyTask(
        employee_id=emp.id,
        task_date=today_str,
        from_time=req.from_time,
        to_time=req.to_time,
        duration_minutes=duration_minutes,
        title=title,
        details=req.details.strip() if req.details and req.details.strip() else None,
        status=req.status,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    task.employee = emp

    return {
        "success": True,
        "message": "تم تسجيل المهمة بنجاح بالتاريخ والوقت الفعلي.",
        "task": _serialize_task(task, tz_offset),
    }


@router.post("/api/v1/tasks/my-tasks", dependencies=[Depends(limit_requests("tasks_my", 60, 60))])
def get_my_daily_tasks(req: EmployeeDailyTaskQuery, db: Session = Depends(get_db)):
    emp = _authenticate_bound_device(db, req.device_fingerprint, req.device_token)
    today_str, tz_offset = _get_company_today(db)
    sub_ids = _get_subordinate_ids(db, emp.id)

    q = (
        db.query(DailyTask)
        .options(joinedload(DailyTask.employee))
        .filter(DailyTask.employee_id == emp.id)
    )
    if req.task_date:
        q = q.filter(DailyTask.task_date == req.task_date)
    else:
        # Default: last 14 days so employee can see today's tasks + recent history
        cutoff = (datetime.strptime(today_str, "%Y-%m-%d") - timedelta(days=14)).strftime("%Y-%m-%d")
        q = q.filter(DailyTask.task_date >= cutoff)

    tasks = q.order_by(DailyTask.task_date.desc(), DailyTask.from_time.desc(), DailyTask.created_at.desc()).limit(200).all()

    today_tasks = [t for t in tasks if t.task_date == today_str]
    today_minutes = sum(int(t.duration_minutes or 0) for t in today_tasks)

    return {
        "today_date": today_str,
        "employee": {
            "employee_code": emp.employee_code,
            "full_name": emp.full_name,
            "department": emp.department or "العام",
            "is_manager": len(sub_ids) > 0,
            "subordinates_count": len(sub_ids),
        },
        "today_summary": {
            "count": len(today_tasks),
            "completed_count": sum(1 for t in today_tasks if t.status == "COMPLETED"),
            "total_minutes": today_minutes,
            "total_hours": round(today_minutes / 60.0, 2),
        },
        "tasks": [_serialize_task(t, tz_offset) for t in tasks],
    }


@router.put("/api/v1/tasks/{task_id}", dependencies=[Depends(limit_requests("tasks_update", 30, 60))])
def update_my_daily_task(task_id: str, req: EmployeeDailyTaskUpdate, db: Session = Depends(get_db)):
    emp = _authenticate_bound_device(db, req.device_fingerprint, req.device_token)
    today_str, tz_offset = _get_company_today(db)

    task = (
        db.query(DailyTask)
        .options(joinedload(DailyTask.employee))
        .filter(DailyTask.id == task_id, DailyTask.employee_id == emp.id)
        .first()
    )
    if not task:
        raise HTTPException(status_code=404, detail="المهمة غير موجودة.")
    if task.task_date != today_str:
        raise HTTPException(status_code=403, detail="لا يمكن تعديل مهام الأيام السابقة حفاظاً على دقة السجل.")

    new_from = req.from_time or task.from_time
    new_to = req.to_time or task.to_time
    task.duration_minutes = _parse_time_range(new_from, new_to)
    task.from_time = new_from
    task.to_time = new_to

    if req.title is not None:
        title = req.title.strip()
        if len(title) < 2:
            raise HTTPException(status_code=400, detail="عنوان المهمة قصير جداً.")
        task.title = title
    if req.details is not None:
        task.details = req.details.strip() if req.details.strip() else None
    if req.status is not None:
        task.status = req.status

    db.commit()
    db.refresh(task)
    return {
        "success": True,
        "message": "تم تحديث المهمة بنجاح.",
        "task": _serialize_task(task, tz_offset),
    }


@router.post("/api/v1/tasks/{task_id}/delete", dependencies=[Depends(limit_requests("tasks_delete", 30, 60))])
def delete_my_daily_task(task_id: str, req: DeviceSessionRequest, db: Session = Depends(get_db)):
    emp = _authenticate_bound_device(db, req.device_fingerprint, req.device_token)
    today_str, _ = _get_company_today(db)

    task = db.query(DailyTask).filter(DailyTask.id == task_id, DailyTask.employee_id == emp.id).first()
    if not task:
        raise HTTPException(status_code=404, detail="المهمة غير موجودة.")
    if task.task_date != today_str:
        raise HTTPException(status_code=403, detail="لا يمكن حذف مهام الأيام السابقة.")

    db.delete(task)
    db.commit()
    return {"success": True, "message": "تم حذف المهمة بنجاح."}


# ==============================================================================
# DIRECT MANAGER ENDPOINTS (View Team Tasks + Comment / Rate)
# ==============================================================================

@router.post("/api/v1/tasks/team-tasks", dependencies=[Depends(limit_requests("tasks_team", 60, 60))])
def get_team_daily_tasks(req: EmployeeDailyTaskQuery, db: Session = Depends(get_db)):
    manager = _authenticate_bound_device(db, req.device_fingerprint, req.device_token)
    today_str, tz_offset = _get_company_today(db)
    target_date = req.task_date or today_str

    sub_ids = _get_subordinate_ids(db, manager.id)
    if not sub_ids:
        return {
            "is_manager": False,
            "task_date": target_date,
            "subordinates": [],
            "missing_employees": [],
            "tasks": [],
        }

    subordinates = (
        db.query(Employee)
        .filter(Employee.id.in_(sub_ids), Employee.is_active == True)
        .order_by(Employee.full_name.asc())
        .all()
    )

    q = (
        db.query(DailyTask)
        .options(joinedload(DailyTask.employee))
        .filter(DailyTask.employee_id.in_(sub_ids), DailyTask.task_date == target_date)
    )
    if req.employee_code:
        q = q.join(Employee, DailyTask.employee_id == Employee.id).filter(
            Employee.employee_code == req.employee_code.strip()
        )

    tasks = q.order_by(DailyTask.from_time.desc(), DailyTask.created_at.desc()).all()
    logged_emp_ids = {t.employee_id for t in tasks}
    checked_in_ids = _get_checked_in_employee_ids_for_date(db, target_date, tz_offset)

    missing_employees = [
        {
            "employee_code": s.employee_code,
            "full_name": s.full_name,
            "department": s.department or "العام",
            "checked_in": s.id in checked_in_ids,
        }
        for s in subordinates
        if s.id not in logged_emp_ids
    ]

    return {
        "is_manager": True,
        "task_date": target_date,
        "today_date": today_str,
        "subordinates": [
            {"employee_code": s.employee_code, "full_name": s.full_name, "department": s.department or "العام"}
            for s in subordinates
        ],
        "missing_employees": missing_employees,
        "tasks": [_serialize_task(t, tz_offset) for t in tasks],
    }


@router.post("/api/v1/tasks/team/{task_id}/review", dependencies=[Depends(limit_requests("tasks_team_review", 40, 60))])
def manager_review_daily_task(task_id: str, req: ManagerDailyTaskReview, db: Session = Depends(get_db)):
    manager = _authenticate_bound_device(db, req.device_fingerprint, req.device_token)
    _, tz_offset = _get_company_today(db)
    sub_ids = _get_subordinate_ids(db, manager.id)

    task = (
        db.query(DailyTask)
        .options(joinedload(DailyTask.employee))
        .filter(DailyTask.id == task_id)
        .first()
    )
    if not task:
        raise HTTPException(status_code=404, detail="المهمة غير موجودة.")
    if task.employee_id not in sub_ids:
        raise HTTPException(status_code=403, detail="غير مصرح لك بمراجعة مهام هذا الموظف.")
    if req.manager_rating is None and (not req.manager_comment or not req.manager_comment.strip()):
        raise HTTPException(status_code=400, detail="يرجى إدخال تقييم أو تعليق على المهمة.")

    if req.manager_rating is not None:
        task.manager_rating = req.manager_rating
    if req.manager_comment is not None:
        task.manager_comment = req.manager_comment.strip() or None
    task.reviewed_by = f"{manager.full_name} ({manager.employee_code})"
    task.reviewed_by_role = "MANAGER"
    task.reviewed_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(task)
    return {
        "success": True,
        "message": "تم حفظ تعليق وتقييم المدير المباشر بنجاح.",
        "task": _serialize_task(task, tz_offset),
    }


# ==============================================================================
# ADMIN ENDPOINTS (View, Filter, Missing-Today Report, Review, Delete, Excel)
# ==============================================================================

def _query_admin_tasks(
    db: Session,
    task_date: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    employee_code: Optional[str] = None,
    department: Optional[str] = None,
    status_filter: Optional[str] = None,
):
    q = db.query(DailyTask).options(joinedload(DailyTask.employee)).join(Employee, DailyTask.employee_id == Employee.id)
    if task_date:
        q = q.filter(DailyTask.task_date == task_date)
    else:
        if date_from:
            q = q.filter(DailyTask.task_date >= date_from)
        if date_to:
            q = q.filter(DailyTask.task_date <= date_to)
    if employee_code:
        q = q.filter(Employee.employee_code == employee_code.strip())
    if department:
        q = q.filter(Employee.department == department.strip())
    if status_filter:
        q = q.filter(DailyTask.status == status_filter.strip())

    return q.order_by(DailyTask.task_date.desc(), DailyTask.from_time.desc(), DailyTask.created_at.desc()).limit(500).all()


@router.get("/api/v1/admin/tasks")
def admin_list_daily_tasks(
    task_date: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    employee_code: Optional[str] = Query(default=None),
    department: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_admin),
):
    today_str, tz_offset = _get_company_today(db)
    effective_date = task_date or (None if (date_from or date_to) else today_str)

    tasks = _query_admin_tasks(
        db,
        task_date=effective_date,
        date_from=date_from,
        date_to=date_to,
        employee_code=employee_code,
        department=department,
        status_filter=status,
    )

    # Determine employees who checked in on check_date (effective_date, single selected day, or today) and have 0 tasks logged
    single_filter_date = date_from if (date_from and date_to and date_from == date_to) else None
    check_date = effective_date or single_filter_date or today_str
    checked_in_ids = _get_checked_in_employee_ids_for_date(db, check_date, tz_offset)
    logged_on_check_date_ids = {
        r[0]
        for r in db.query(DailyTask.employee_id).filter(DailyTask.task_date == check_date).distinct().all()
    }

    missing_ids = checked_in_ids - logged_on_check_date_ids
    missing_employees = []
    if missing_ids:
        emps = (
            db.query(Employee)
            .filter(Employee.id.in_(missing_ids), Employee.is_active == True)
            .order_by(Employee.full_name.asc())
            .all()
        )
        missing_employees = [
            {
                "employee_code": e.employee_code,
                "full_name": e.full_name,
                "department": e.department or "العام",
            }
            for e in emps
        ]

    total_minutes = sum(int(t.duration_minutes or 0) for t in tasks)
    unique_employees = len({t.employee_id for t in tasks})

    return {
        "today_date": today_str,
        "check_date": check_date,
        "summary": {
            "total_tasks": len(tasks),
            "completed_tasks": sum(1 for t in tasks if t.status == "COMPLETED"),
            "in_progress_tasks": sum(1 for t in tasks if t.status == "IN_PROGRESS"),
            "postponed_tasks": sum(1 for t in tasks if t.status == "POSTPONED"),
            "total_minutes": total_minutes,
            "total_hours": round(total_minutes / 60.0, 2),
            "employees_logged": unique_employees,
            "checked_in_count": len(checked_in_ids),
            "missing_today_count": len(missing_employees),
        },
        "missing_employees": missing_employees,
        "tasks": [_serialize_task(t, tz_offset) for t in tasks],
    }


@router.post("/api/v1/admin/tasks/{task_id}/review")
def admin_review_daily_task(
    task_id: str,
    req: AdminDailyTaskReview,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_admin),
):
    _, tz_offset = _get_company_today(db)
    task = (
        db.query(DailyTask)
        .options(joinedload(DailyTask.employee))
        .filter(DailyTask.id == task_id)
        .first()
    )
    if not task:
        raise HTTPException(status_code=404, detail="المهمة غير موجودة.")
    if req.manager_rating is None and (not req.manager_comment or not req.manager_comment.strip()):
        raise HTTPException(status_code=400, detail="يرجى إدخال تقييم أو تعليق على المهمة.")

    if req.manager_rating is not None:
        task.manager_rating = req.manager_rating
    if req.manager_comment is not None:
        task.manager_comment = req.manager_comment.strip() or None
    task.reviewed_by = admin.full_name or admin.username
    task.reviewed_by_role = "ADMIN"
    task.reviewed_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(task)
    return {
        "success": True,
        "message": "تم حفظ التقييم والتعليق بنجاح.",
        "task": _serialize_task(task, tz_offset),
    }


@router.delete("/api/v1/admin/tasks/{task_id}")
def admin_delete_daily_task(
    task_id: str,
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_admin),
):
    task = db.query(DailyTask).filter(DailyTask.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="المهمة غير موجودة.")
    db.delete(task)
    db.commit()
    return {"success": True, "message": "تم حذف المهمة بنجاح."}


@router.get("/api/v1/admin/tasks/export-excel")
def admin_export_daily_tasks_excel(
    task_date: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    employee_code: Optional[str] = Query(default=None),
    department: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_admin),
):
    today_str, tz_offset = _get_company_today(db)
    effective_date = task_date or (None if (date_from or date_to) else today_str)

    tasks = _query_admin_tasks(
        db,
        task_date=effective_date,
        date_from=date_from,
        date_to=date_to,
        employee_code=employee_code,
        department=department,
        status_filter=status,
    )

    wb = Workbook()
    ws = wb.active
    ws.title = "المهام اليومية"
    ws.sheet_view.rightToLeft = True

    header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    cell_font = Font(name="Calibri", size=10, color="1E293B")
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    headers = [
        "التاريخ",
        "كود الموظف",
        "اسم الموظف",
        "القسم",
        "من الساعة",
        "إلى الساعة",
        "المدة (دقيقة)",
        "المهمة",
        "التفاصيل",
        "الحالة",
        "التقييم (من 5)",
        "تعليق المدير / الإدارة",
        "تمت المراجعة بواسطة",
        "وقت التسجيل الفعلي",
    ]
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    ws.row_dimensions[1].height = 26

    for t in tasks:
        row_data = _serialize_task(t, tz_offset)
        ws.append([
            row_data["task_date"],
            row_data["employee_code"],
            row_data["employee_name"],
            row_data["employee_department"],
            row_data["from_time"],
            row_data["to_time"],
            row_data["duration_minutes"],
            row_data["title"],
            row_data["details"] or "",
            row_data["status_ar"],
            row_data["manager_rating"] if row_data["manager_rating"] is not None else "",
            row_data["manager_comment"] or "",
            row_data["reviewed_by"] or "",
            row_data["created_at_local"] or "",
        ])
        r_idx = ws.max_row
        for c_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=r_idx, column=c_idx)
            cell.font = cell_font
            cell.border = border
            cell.alignment = Alignment(
                horizontal="right" if c_idx in (3, 8, 9, 12, 13) else "center",
                vertical="center",
                wrap_text=True,
            )

    col_widths = [13, 13, 24, 16, 11, 11, 13, 30, 36, 13, 13, 30, 22, 19]
    for i, width in enumerate(col_widths, start=1):
        col_letter = ws.cell(row=1, column=i).column_letter
        ws.column_dimensions[col_letter].width = width

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)

    label = effective_date or f"{date_from or 'all'}_to_{date_to or 'all'}"
    filename = f"daily_tasks_{label}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
