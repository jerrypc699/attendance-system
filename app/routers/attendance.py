from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.database import get_db
from app.models import AttendanceLog, Branch, Device, Employee, FraudAlert, HRRequest
from app.schemas import (
    ChallengeRequest,
    ChallengeResponse,
    DeviceSessionRequest,
    EmployeeAttendanceHistoryQuery,
    MobileEnrollRequest,
    PunchVerificationRequest,
    PunchVerificationResponse,
)
from app.security.auth import (
    generate_device_token,
    get_client_ip,
    hash_secret_token,
    verify_activation_code,
)
from app.security.biometric_verifier import BiometricVerifier
from app.security.device_verifier import DeviceVerifier
from app.security.face_ai import FaceAIEngine, SFACE_MODEL_VERSION
from app.security.geo_verifier import GeoAntiSpoofEngine, GeoVerifier, _ip_matches_allowed
from app.security.geoip_verifier import verify_ip_geo_against_branch
from app.security.cell_tower_verifier import (
    extract_cell_tower,
    learn_branch_cell_tower,
    verify_cell_tower_against_branch,
)
from app.security.rate_limiter import limit_requests
from app.settings_store import get_runtime_settings
from app.storage import save_snapshot_from_base64

router = APIRouter(prefix="/api/v1/attendance", tags=["Attendance Punch"])


def _get_employee_assigned_branch_ids(emp: Employee) -> list[str]:
    raw = emp.allowed_branch_ids if isinstance(emp.allowed_branch_ids, list) and len(emp.allowed_branch_ids) > 0 else ([emp.branch_id] if emp.branch_id else [])
    return list(dict.fromkeys([str(bid).strip() for bid in raw if str(bid or "").strip()]))


def _get_manager_team_stats(db: Session, emp: Employee) -> tuple[Optional[str], bool, int, int]:
    """Returns (manager_name, is_manager, subordinates_count, team_pending_count)."""
    mgr_name = emp.manager.full_name if emp.manager else None
    sub_ids = [
        row[0]
        for row in db.query(Employee.id).filter(Employee.manager_id == emp.id, Employee.is_active == True, Employee.id != emp.id).all()
    ]
    if sub_ids:
        pending_cnt = (
            db.query(HRRequest)
            .filter(
                HRRequest.status == "PENDING",
                HRRequest.employee_id != emp.id,
                (HRRequest.assigned_manager_id == emp.id) | (HRRequest.employee_id.in_(sub_ids)),
            )
            .count()
        )
    else:
        pending_cnt = (
            db.query(HRRequest)
            .filter(
                HRRequest.status == "PENDING",
                HRRequest.employee_id != emp.id,
                HRRequest.assigned_manager_id == emp.id,
            )
            .count()
        )
    return mgr_name, (len(sub_ids) > 0 or pending_cnt > 0), len(sub_ids), pending_cnt


def _get_active_mission_today(db: Session, employee_id: str, server_time: datetime, cfg: dict) -> Optional[HRRequest]:
    """Returns an APPROVED Mission covering today's local date for this employee, if any."""
    tz_offset = int(cfg.get("TIMEZONE_OFFSET_HOURS", 2))
    today_local = (server_time + timedelta(hours=tz_offset)).strftime("%Y-%m-%d")
    return (
        db.query(HRRequest)
        .filter(
            HRRequest.employee_id == employee_id,
            HRRequest.request_category == "MISSION",
            HRRequest.status == "APPROVED",
            HRRequest.start_date <= today_local,
            HRRequest.end_date >= today_local,
        )
        .order_by(HRRequest.created_at.desc())
        .first()
    )


def _find_active_employee(db: Session, employee_code: str) -> Optional[Employee]:
    code_raw = employee_code.strip()
    if not code_raw:
        return None
    upper = code_raw.upper()
    return (
        db.query(Employee)
        .filter(
            Employee.is_active == True,
            (
                (Employee.employee_code == code_raw)
                | (Employee.employee_code == upper)
                | (Employee.employee_code == f"EMP-{code_raw}")
                | (Employee.employee_code == f"EMP-{upper}")
            ),
        )
        .first()
    )


def _is_employee_activated(emp: Employee) -> bool:
    """An employee is activated if face is enrolled OR device is bound without a pending activation code."""
    return bool(emp.is_face_enrolled or (emp.bound_device_id and not emp.enrollment_token_hash))


def _get_effective_punch_auth_mode(emp: Optional[Employee], cfg: dict) -> str:
    if emp and not emp.is_face_enrolled and emp.bound_device_id and not emp.enrollment_token_hash:
        # Activated without camera -> always default to FINGERPRINT/Device mode unless explicitly overridden to FINGERPRINT
        raw = emp.punch_auth_mode or "FINGERPRINT"
    else:
        raw = (emp.punch_auth_mode if (emp and emp.punch_auth_mode) else cfg.get("PUNCH_AUTH_MODE", "FACE")) or "FACE"
    mode = str(raw).strip().upper()
    return mode if mode in ("FACE", "FINGERPRINT", "BOTH", "ANY") else "FACE"


AUTH_METHOD_LABELS_AR = {
    "FACE": "بصمة الوجه",
    "FINGERPRINT": "بصمة الهاتف",
    "BOTH": "الوجه + بصمة الهاتف",
}


@router.get("/app-config")
def get_public_app_config(db: Session = Depends(get_db)):
    """Safe public metadata for the PWA & Flutter apps (no sensitive data)."""
    branches = db.query(Branch).filter(Branch.is_active == True).all()
    any_qr_required = any(b.require_qr_code for b in branches)
    cfg = get_runtime_settings(db)
    return {
        "company_name": settings.COMPANY_NAME,
        "android_apk_url": settings.ANDROID_APK_URL,
        "android_latest_version": settings.ANDROID_LATEST_VERSION,
        "qr_enabled": any_qr_required or len(branches) > 0,
        "qr_required": any_qr_required,
        "punch_auth_mode": _get_effective_punch_auth_mode(None, cfg),
        "server_time_utc": datetime.now(timezone.utc).isoformat(),
    }


@router.get(
    "/kiosk-qr/{branch_code}",
    dependencies=[Depends(limit_requests("kiosk_qr", max_requests=60, window_seconds=60))],
)
def get_kiosk_rotating_qr(branch_code: str, key: str, db: Session = Depends(get_db)):
    """Long-lived lobby display endpoint authenticated via branch-specific kiosk_key."""
    import hashlib
    import hmac
    from app.security.qr_verifier import RotatingQRVerifier

    branch = db.query(Branch).filter(Branch.code == branch_code.strip().upper(), Branch.is_active == True).first()
    if not branch or not branch.qr_secret:
        raise HTTPException(status_code=404, detail="الفرع غير موجود.")
    expected_key = hashlib.sha256(f"kiosk:{branch.qr_secret}".encode("utf-8")).hexdigest()[:24]
    if not hmac.compare_digest(key.strip(), expected_key):
        raise HTTPException(status_code=403, detail="مفتاح شاشة المدخل غير صالح.")
    cfg = get_runtime_settings(db)
    data = RotatingQRVerifier.generate_token(
        branch_code=branch.code,
        qr_secret=branch.qr_secret,
        rotation_seconds=int(cfg["QR_ROTATION_SECONDS"]),
    )
    data["branch_name"] = branch.name
    data["company_name"] = settings.COMPANY_NAME
    return data


@router.post(
    "/device-session",
    dependencies=[Depends(limit_requests("device_session", max_requests=40, window_seconds=60))],
)
def resolve_bound_device_session(payload: DeviceSessionRequest, db: Session = Depends(get_db)):
    """
    Recognizes an already-bound employee phone automatically on app launch so the employee
    never has to type their employee code again. Strictly verifies hardware fingerprint,
    block/trust status, and cryptographic device_token.
    """
    import secrets

    device = db.query(Device).filter(Device.device_fingerprint == payload.device_fingerprint.strip()).first()
    if not device:
        raise HTTPException(status_code=404, detail="الجهاز غير مسجل بعد.")
    if device.is_blocked:
        raise HTTPException(status_code=403, detail="هذا الهاتف محظور من قبل مسؤول النظام.")
    if not device.is_trusted:
        raise HTTPException(status_code=403, detail="سلامة هذا الهاتف غير موثوقة.")

    if device.device_token_hash:
        if not payload.device_token:
            raise HTTPException(status_code=403, detail="مفتاح توثيق الجهاز مفقود.")
        if not secrets.compare_digest(hash_secret_token(payload.device_token), device.device_token_hash):
            raise HTTPException(status_code=403, detail="مفتاح توثيق الجهاز غير صالح.")

    emp = (
        db.query(Employee)
        .filter(Employee.bound_device_id == device.id, Employee.is_active == True)
        .first()
    )
    if not emp:
        raise HTTPException(status_code=404, detail="هذا الهاتف غير مربوط بأي موظف نشط حالياً.")

    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    last_punch = (
        db.query(AttendanceLog)
        .filter(
            AttendanceLog.employee_id == emp.id,
            AttendanceLog.status == "APPROVED",
            AttendanceLog.server_timestamp >= today_start,
        )
        .order_by(AttendanceLog.server_timestamp.desc())
        .first()
    )

    device.last_seen_at = datetime.now(timezone.utc)
    db.commit()

    cfg = get_runtime_settings(db)
    active_mission = _get_active_mission_today(db, emp.id, datetime.now(timezone.utc), cfg)
    mgr_name, is_mgr, sub_cnt, team_pending = _get_manager_team_stats(db, emp)

    return {
        "employee_code": emp.employee_code,
        "full_name": emp.full_name,
        "department": emp.department or "العام",
        "branch_id": emp.branch_id,
        "allowed_branch_ids": _get_employee_assigned_branch_ids(emp),
        "branch_name": emp.branch.name if emp.branch else None,
        "branch_code": emp.branch.code if emp.branch else None,
        "manager_name": mgr_name,
        "is_manager": is_mgr,
        "subordinates_count": sub_cnt,
        "team_pending_count": team_pending,
        "is_face_enrolled": emp.is_face_enrolled,
        "is_activated": _is_employee_activated(emp),
        "is_device_bound": True,
        "punch_auth_mode": _get_effective_punch_auth_mode(emp, cfg),
        "requires_activation_code": not _is_employee_activated(emp),
        "last_punch_today": last_punch.punch_type if last_punch else None,
        "active_mission_today": (
            {"subtype": active_mission.request_subtype, "location": active_mission.location_name or "مأمورية معتمدة"}
            if active_mission
            else None
        ),
        "is_active": emp.is_active,
    }


@router.get(
    "/status/{employee_code}",
    dependencies=[Depends(limit_requests("emp_status", max_requests=25, window_seconds=60))],
)
def get_employee_enrollment_status(employee_code: str, db: Session = Depends(get_db)):
    """Returns minimal enrollment status without leaking private PII (no email/phone leak)."""
    emp = _find_active_employee(db, employee_code)
    if not emp:
        raise HTTPException(
            status_code=404,
            detail=f"كود الموظف '{employee_code}' غير موجود أو غير نشط! يرجى مراجعة إدارة الموارد البشرية.",
        )

    # Check today's last approved punch so the UI knows whether to highlight Check-In or Check-Out
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    last_punch = (
        db.query(AttendanceLog)
        .filter(
            AttendanceLog.employee_id == emp.id,
            AttendanceLog.status == "APPROVED",
            AttendanceLog.server_timestamp >= today_start,
        )
        .order_by(AttendanceLog.server_timestamp.desc())
        .first()
    )

    cfg = get_runtime_settings(db)
    active_mission = _get_active_mission_today(db, emp.id, datetime.now(timezone.utc), cfg)
    mgr_name, is_mgr, sub_cnt, team_pending = _get_manager_team_stats(db, emp)

    return {
        "employee_code": emp.employee_code,
        "full_name": emp.full_name,
        "department": emp.department or "العام",
        "branch_id": emp.branch_id,
        "allowed_branch_ids": _get_employee_assigned_branch_ids(emp),
        "branch_name": emp.branch.name if emp.branch else None,
        "branch_code": emp.branch.code if emp.branch else None,
        "manager_name": mgr_name,
        "is_manager": is_mgr,
        "subordinates_count": sub_cnt,
        "team_pending_count": team_pending,
        "is_face_enrolled": emp.is_face_enrolled,
        "is_activated": _is_employee_activated(emp),
        "is_device_bound": bool(emp.bound_device_id),
        "punch_auth_mode": _get_effective_punch_auth_mode(emp, cfg),
        "requires_activation_code": not _is_employee_activated(emp),
        "last_punch_today": last_punch.punch_type if last_punch else None,
        "active_mission_today": (
            {"subtype": active_mission.request_subtype, "location": active_mission.location_name or "مأمورية معتمدة"}
            if active_mission
            else None
        ),
        "is_active": emp.is_active,
    }


@router.post(
    "/enroll-mobile",
    dependencies=[Depends(limit_requests("enroll_mobile", max_requests=10, window_seconds=300))],
)
def enroll_face_from_mobile(payload: MobileEnrollRequest, request: Request, db: Session = Depends(get_db)):
    """
    Secure First-Time Onboarding:
      1. Requires HR-issued single-use Activation Code (prevents unauthorized takeover).
      2. Server runs YuNet + SFace AI on the live camera photo to extract genuine 128-d face vector.
      3. Binds this physical phone 1:1 and returns a cryptographic server-issued `device_token`.
    """
    client_ip = get_client_ip(request)

    # Strict OS Policy: Allow ONLY Android & iPhone (iOS). Block Windows / macOS / Linux / Desktop!
    _enroll_os = (payload.os_name or "").strip().lower()
    _enroll_model = (payload.device_model or "").strip().lower()
    _enroll_os_ver = (payload.os_version or "").strip().lower()
    _is_forbidden_os = (
        _enroll_os not in ("android", "ios")
        or any(k in _enroll_model for k in ("windows", "win32", "win64", "desktop", "macintosh", "x11", "ubuntu"))
        or any(k in _enroll_os_ver for k in ("windows", "win32", "win64", "macos", "x86_64", "amd64"))
    )
    if _is_forbidden_os:
        raise HTTPException(
            status_code=403,
            detail="UNSUPPORTED_PLATFORM: يُسمح فقط بتفعيل هواتف أندرويد (Android) أو آيفون (iPhone). تم منع تفعيل أجهزة ويندوز والكمبيوتر.",
        )

    emp = _find_active_employee(db, payload.employee_code)
    if not emp:
        raise HTTPException(status_code=404, detail="الموظف غير موجود أو غير نشط.")

    if _is_employee_activated(emp):
        raise HTTPException(
            status_code=400,
            detail="FACE_ALREADY_ENROLLED: هذا الحساب مفعّل مسبقاً لهذا الموظف. لإعادة التفعيل اطلب إعادة تعيين من الإدارة.",
        )

    # Verify HR-issued single-use activation code
    now = datetime.now(timezone.utc)
    if not emp.enrollment_token_hash or not verify_activation_code(payload.activation_code, emp.enrollment_token_hash):
        db.add(
            FraudAlert(
                employee_id=emp.id,
                alert_type="INVALID_ACTIVATION_CODE",
                severity="HIGH",
                details={"attempted_code": payload.activation_code[:12]},
                client_ip=client_ip,
            )
        )
        db.commit()
        raise HTTPException(
            status_code=403,
            detail="INVALID_ACTIVATION_CODE: كود التفعيل غير صحيح! يرجى الحصول على كود التفعيل من إدارة الموارد البشرية.",
        )

    if emp.enrollment_token_expires_at:
        exp = emp.enrollment_token_expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if now > exp:
            raise HTTPException(
                status_code=403,
                detail="ACTIVATION_CODE_EXPIRED: انتهت صلاحية كود التفعيل (48 ساعة). اطلب كوداً جديداً من الإدارة.",
            )

    cfg = get_runtime_settings(db)
    require_ai = bool(cfg["REQUIRE_SERVER_FACE_AI"])
    passive_threshold = float(cfg["PASSIVE_LIVENESS_THRESHOLD"])
    effective_mode = _get_effective_punch_auth_mode(emp, cfg)

    is_camera_less = bool(
        payload.no_camera_detected
        or payload.skip_face_enrollment
        or (effective_mode == "FINGERPRINT" and not payload.face_image and not payload.face_embedding)
    )

    if is_camera_less:
        # Camera-less phone activation: bind hardware device 1:1 and auto-switch employee to Fingerprint/Device mode
        embedding = None
        model_version = "device_fingerprint_only"
        ref_photo_path = None
        face_enrolled_now = False
    elif require_ai and FaceAIEngine.is_available():
        if not payload.face_image:
            raise HTTPException(
                status_code=400,
                detail="FACE_IMAGE_REQUIRED: يجب التقاط صورة حية من الكاميرا لتسجيل بصمة الوجه.",
            )
        ok, err, embedding, liveness_score = FaceAIEngine.enroll_from_image(
            payload.face_image, passive_threshold=passive_threshold
        )
        if not ok:
            raise HTTPException(status_code=400, detail=err)
        model_version = SFACE_MODEL_VERSION
        ref_photo_path = save_snapshot_from_base64(payload.face_image, prefix="ref")
        face_enrolled_now = True
    else:
        if payload.liveness_score < 0.70:
            raise HTTPException(status_code=400, detail="LOW_LIVENESS: فشل فحص الحيوية.")
        if not payload.face_embedding or len(payload.face_embedding) < 128:
            raise HTTPException(status_code=400, detail="FACE_EMBEDDING_REQUIRED: متجه الوجه مطلوب.")
        embedding = payload.face_embedding
        model_version = SFACE_MODEL_VERSION if len(embedding) == 128 else "legacy_512"
        ref_photo_path = None
        face_enrolled_now = True

    # Prevent binding a blocked device or a device already actively bound to another employee
    device = db.query(Device).filter(Device.device_fingerprint == payload.device_fingerprint).first()
    if device:
        if device.is_blocked:
            raise HTTPException(status_code=403, detail="DEVICE_BLOCKED: هذا الهاتف محظور من قبل مسؤول النظام.")
        other_emp = (
            db.query(Employee)
            .filter(Employee.bound_device_id == device.id, Employee.id != emp.id, Employee.is_active == True)
            .first()
        )
        if other_emp:
            raise HTTPException(
                status_code=403,
                detail="DEVICE_ALREADY_BOUND_TO_OTHER: هذا الهاتف مربوط بالفعل بموظف آخر! لا يُسمح بمشاركة الهاتف بين موظفين.",
            )
    else:
        device = Device(
            device_fingerprint=payload.device_fingerprint,
            device_model=payload.device_model[:100],
            os_name=payload.os_name[:20],
            os_version=payload.os_version[:50],
            is_trusted=True,
        )
        db.add(device)
        db.flush()

    # Issue cryptographic single-device token stored securely on phone
    raw_device_token, token_hash = generate_device_token()
    device.device_token_hash = token_hash
    device.last_seen_at = now

    # Complete enrollment & consume single-use activation code
    emp.bound_device_id = device.id
    emp.face_embedding = embedding
    emp.face_model_version = model_version
    emp.face_reference_photo = ref_photo_path
    emp.is_face_enrolled = face_enrolled_now
    if is_camera_less:
        emp.punch_auth_mode = "FINGERPRINT"
    emp.enrollment_token_hash = None
    emp.enrollment_token_expires_at = None
    db.commit()

    final_auth_mode = _get_effective_punch_auth_mode(emp, cfg)
    return {
        "success": True,
        "message": (
            f"تم تفعيل حساب {emp.full_name} وربط الهاتف بنجاح بدون كاميرا (وضع بصمة الهاتف/الجهاز)!"
            if is_camera_less
            else f"تم تفعيل حساب {emp.full_name} وحفظ بصمة الوجه (AI) وربط الهاتف بنجاح!"
        ),
        "employee_code": emp.employee_code,
        "employee_name": emp.full_name,
        "device_model": device.device_model,
        "device_token": raw_device_token,
        "is_activated": True,
        "is_face_enrolled": face_enrolled_now,
        "punch_auth_mode": final_auth_mode,
    }


@router.post(
    "/challenge",
    response_model=ChallengeResponse,
    dependencies=[Depends(limit_requests("punch_challenge", max_requests=30, window_seconds=60))],
)
def get_liveness_challenge(payload: ChallengeRequest, db: Session = Depends(get_db)):
    """Step 1: Issue a short-lived single-use challenge nonce with randomized active liveness actions."""
    employee = _find_active_employee(db, payload.employee_code)
    if not employee:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="الموظف غير موجود أو غير نشط.")

    is_valid_device, dev_err, _ = DeviceVerifier.verify_device_binding(
        db, employee, payload.device_fingerprint, payload.device_token
    )
    if not is_valid_device:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=dev_err)

    challenge = BiometricVerifier.create_challenge(db, employee)
    now = datetime.now(timezone.utc)
    exp = challenge.expires_at.replace(tzinfo=timezone.utc) if challenge.expires_at.tzinfo is None else challenge.expires_at
    remaining_secs = max(0, int((exp - now).total_seconds()))

    return ChallengeResponse(
        nonce=challenge.nonce,
        expected_actions=challenge.expected_actions,
        expires_in_seconds=remaining_secs,
        expires_at=challenge.expires_at,
    )


@router.post(
    "/punch",
    response_model=PunchVerificationResponse,
    dependencies=[Depends(limit_requests("attendance_punch", max_requests=30, window_seconds=60))],
)
def verify_and_punch(payload: PunchVerificationRequest, request: Request, db: Session = Depends(get_db)):
    """
    Step 2: Multi-layer Anti-Cheat verification and punch execution:
      1. Employee active check & duplicate punch guard
      2. 1:1 Hardware Device Binding + Server-Issued Device Token check
      3. Server-Side AI Face Detection + Multi-Frame Active & Passive Liveness + SFace 1:1 Match
      4. Anti-Mock GPS, Accuracy & Geofence check
      5. Physical Anchor check (Office Public IP / Rotating Entrance QR / Wi-Fi BSSID / BLE Beacon)
    """
    server_time = datetime.now(timezone.utc)
    client_ip = get_client_ip(request)
    cfg = get_runtime_settings(db)

    # Layer 1: Employee status
    employee = _find_active_employee(db, payload.employee_code)
    if not employee:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="الموظف غير موجود أو غير نشط.")

    # Layer 2: Hardware Device Binding + Cryptographic Device Token
    device_ok, dev_err, device = DeviceVerifier.verify_device_binding(
        db, employee, payload.device_fingerprint, payload.device_token
    )
    if not device_ok:
        db.add(
            FraudAlert(
                employee_id=employee.id,
                device_id=device.id if device else None,
                alert_type="UNAUTHORIZED_DEVICE_ATTEMPT",
                severity="HIGH",
                details={"error": dev_err, "fingerprint": payload.device_fingerprint[:32]},
                client_ip=client_ip,
            )
        )
        db.commit()
        return PunchVerificationResponse(
            success=False,
            status="REJECTED",
            server_timestamp=server_time,
            message="تم رفض البصمة: جهاز غير مصرح له.",
            rejection_reason=dev_err,
        )

    # Layer 2.2: Strict OS Policy (Android & iPhone ONLY) + Block Android PWA/Browser punches
    _os_name = (device.os_name or "").strip().lower()
    _dev_model = (device.device_model or "").strip().lower()
    _dev_os_ver = (device.os_version or "").strip().lower()
    _client_plat = (payload.client_platform or "").strip().lower()

    if (
        _os_name not in ("android", "ios")
        or any(k in _dev_model for k in ("windows", "win32", "win64", "desktop", "macintosh"))
        or any(k in _dev_os_ver for k in ("windows", "win32", "win64"))
    ):
        os_err = "UNSUPPORTED_PLATFORM: يُسمح فقط باستخدام هواتف أندرويد (Android) أو آيفون (iPhone). تم منع أجهزة ويندوز والكمبيوتر."
        db.add(
            FraudAlert(
                employee_id=employee.id,
                device_id=device.id,
                alert_type="UNSUPPORTED_PLATFORM_BLOCKED",
                severity="HIGH",
                details={"os_name": device.os_name, "device_model": device.device_model, "client_platform": payload.client_platform},
                client_ip=client_ip,
            )
        )
        db.commit()
        return PunchVerificationResponse(
            success=False,
            status="REJECTED",
            server_timestamp=server_time,
            message=os_err,
            rejection_reason=os_err,
        )

    if bool(cfg.get("BLOCK_ANDROID_PWA_PUNCH", True)):
        if _os_name == "android" and ("pwa" in _dev_model or _client_plat == "web"):
            android_url = str(cfg.get("LATEST_ANDROID_DOWNLOAD_URL") or "https://walaahr.dpdns.org/download-apk")
            pwa_err = (
                "ANDROID_PWA_BLOCKED: تم إيقاف تسجيل البصمة عبر المتصفح (PWA) لأجهزة أندرويد لمنع التلاعب بالموقع. "
                f"يرجى تحميل التطبيق الرسمي (Android APK) من الرابط التالي: {android_url} "
                "والتواصل مع الإدارة لإعادة ربط جهازك."
            )
            db.add(
                FraudAlert(
                    employee_id=employee.id,
                    device_id=device.id,
                    alert_type="ANDROID_PWA_BLOCKED",
                    severity="HIGH",
                    details={
                        "device_model": device.device_model,
                        "os_name": device.os_name,
                        "client_platform": payload.client_platform,
                    },
                    client_ip=client_ip,
                )
            )
            db.add(
                AttendanceLog(
                    employee_id=employee.id,
                    device_id=device.id,
                    punch_type=payload.punch_type,
                    server_timestamp=server_time,
                    client_timestamp=payload.client_timestamp,
                    status="REJECTED",
                    rejection_reason=pwa_err,
                    latitude=payload.latitude,
                    longitude=payload.longitude,
                    gps_accuracy_meters=payload.gps_accuracy_meters,
                    is_mock_location_detected=payload.is_mock_location,
                    auth_method=(payload.auth_method or "FACE").strip().upper(),
                    device_biometric_verified=bool(payload.device_biometric_verified),
                    client_ip=client_ip,
                )
            )
            db.commit()
            return PunchVerificationResponse(
                success=False,
                status="REJECTED",
                server_timestamp=server_time,
                message=f"تم إيقاف البصمة عبر المتصفح لأجهزة أندرويد. حمّل تطبيق Android الرسمي من: {android_url}",
                rejection_reason=pwa_err,
            )

    # Layer 2.3: Block outdated native app versions (v2.0.31 and older lack HMAC signature & multi-sample GPS telemetry,
    # and when MIN_APP_VERSION is configured, block any native app missing app_version or older than MIN_APP_VERSION)
    if bool(cfg.get("REQUIRE_LATEST_APP_VERSION", True)):
        _is_pwa_device = "pwa" in _dev_model or _client_plat == "web"
        _has_new_telemetry = bool(
            payload.device_signature
            or (isinstance(payload.gps_samples, list) and len(payload.gps_samples) > 0)
            or payload.gps_fix_timestamp_ms is not None
        )
        _min_app_ver = str(cfg.get("MIN_APP_VERSION") or "").strip()
        _is_below_min_ver = False
        if _min_app_ver and not _is_pwa_device:
            def _ver_tuple(raw: Optional[str]) -> tuple[int, ...]:
                s = (raw or "").strip().lstrip("vV").split("+")[0]
                if not s:
                    return ()
                parts = []
                for p in s.split("."):
                    try:
                        parts.append(int(p))
                    except ValueError:
                        return ()
                return tuple(parts)
            _client_vt = _ver_tuple(payload.app_version)
            _min_vt = _ver_tuple(_min_app_ver)
            if _min_vt and (not _client_vt or _client_vt < _min_vt):
                _is_below_min_ver = True

        if not _is_pwa_device and (not _has_new_telemetry or _is_below_min_ver):
            android_url = str(cfg.get("LATEST_ANDROID_DOWNLOAD_URL") or "https://walaahr.dpdns.org/download-apk")
            ios_url = str(cfg.get("LATEST_IOS_DOWNLOAD_URL") or "https://github.com/jerrypc699/attendance-system/releases/download/v2.0.32/WalaaHR-iOS-unsigned.ipa")
            dl_url = ios_url if _os_name == "ios" else android_url
            platform_label = "iPhone (iOS)" if _os_name == "ios" else "Android"
            ver_err = (
                f"APP_UPDATE_REQUIRED: نسختك من التطبيق قديمة وتم إيقافها لأسباب أمنية. "
                f"يجب تحديث التطبيق إلى آخر إصدار ({platform_label}) من الرابط التالي: {dl_url}"
            )
            db.add(
                FraudAlert(
                    employee_id=employee.id,
                    device_id=device.id,
                    alert_type="OUTDATED_APP_VERSION",
                    severity="MEDIUM",
                    details={
                        "os_name": device.os_name,
                        "device_model": device.device_model,
                        "client_platform": payload.client_platform,
                        "client_app_version": payload.app_version,
                        "min_app_version": _min_app_ver or None,
                        "download_url": dl_url,
                    },
                    client_ip=client_ip,
                )
            )
            db.commit()
            return PunchVerificationResponse(
                success=False,
                status="REJECTED",
                server_timestamp=server_time,
                message=f"يجب تحديث التطبيق إلى آخر نسخة ({platform_label}). رابط التحميل: {dl_url}",
                rejection_reason=ver_err,
                telemetry_details={
                    "update_required": True,
                    "download_url": dl_url,
                    "android_download_url": android_url,
                    "ios_download_url": ios_url,
                },
            )

    # Layer 2.5: HMAC-SHA256 Request Signature verification (blocks hand-crafted POST requests)
    sig_ok, sig_err = DeviceVerifier.verify_punch_hmac_signature(
        device_token=payload.device_token,
        provided_signature=payload.device_signature,
        nonce=payload.nonce,
        punch_type=payload.punch_type,
        latitude=payload.latitude,
        longitude=payload.longitude,
        device_fingerprint=payload.device_fingerprint,
        require_signature=bool(cfg.get("REQUIRE_PUNCH_HMAC_SIGNATURE", False)),
    )
    if not sig_ok:
        db.add(
            FraudAlert(
                employee_id=employee.id,
                device_id=device.id,
                alert_type="REQUEST_SIGNATURE_TAMPERING",
                severity="CRITICAL",
                details={"error": sig_err, "client_platform": payload.client_platform},
                client_ip=client_ip,
            )
        )
        db.commit()
        return PunchVerificationResponse(
            success=False,
            status="REJECTED",
            server_timestamp=server_time,
            message="تم رفض البصمة: توقيع الطلب الأمني غير صالح.",
            rejection_reason=sig_err,
        )

    # Duplicate Punch Guard (prevents double CHECK_IN or CHECK_OUT without CHECK_IN today)
    if bool(cfg["PREVENT_DUPLICATE_PUNCH"]):
        today_start = server_time.replace(hour=0, minute=0, second=0, microsecond=0)
        last_today = (
            db.query(AttendanceLog)
            .filter(
                AttendanceLog.employee_id == employee.id,
                AttendanceLog.status == "APPROVED",
                AttendanceLog.server_timestamp >= today_start,
            )
            .order_by(AttendanceLog.server_timestamp.desc())
            .first()
        )
        if payload.punch_type == "CHECK_IN" and last_today and last_today.punch_type == "CHECK_IN":
            return PunchVerificationResponse(
                success=False,
                status="REJECTED",
                server_timestamp=server_time,
                message="تم تسجيل حضورك بالفعل اليوم!",
                rejection_reason="DUPLICATE_CHECK_IN: لقد قمت بتسجيل الحضور بالفعل ولم تسجل انصراف بعد.",
            )
        if payload.punch_type == "CHECK_OUT" and (not last_today or last_today.punch_type != "CHECK_IN"):
            return PunchVerificationResponse(
                success=False,
                status="REJECTED",
                server_timestamp=server_time,
                message="لا يمكن تسجيل الانصراف قبل تسجيل الحضور!",
                rejection_reason="CHECK_OUT_WITHOUT_CHECK_IN: لا يوجد تسجيل حضور نشط اليوم لتسجيل الانصراف عليه.",
            )

    # Save snapshot to disk cleanly (never bloat database with raw base64)
    primary_raw_snapshot = payload.face_snapshot or (payload.liveness_frames[-1] if payload.liveness_frames else None)
    saved_snapshot_url = save_snapshot_from_base64(primary_raw_snapshot, prefix="punch")

    # Layer 3: Biometric Verification (Supports FACE | FINGERPRINT | BOTH based on System / Employee policy)
    effective_mode = _get_effective_punch_auth_mode(employee, cfg)
    req_method = (payload.auth_method or "FACE").strip().upper()
    device_bio_ok = bool(payload.device_biometric_verified)

    policy_err = None
    if effective_mode == "FACE" and req_method not in ("FACE", "BOTH"):
        policy_err = "AUTH_MODE_POLICY: النظام يتطلب التحقق ببصمة الوجه."
    elif effective_mode == "FINGERPRINT" and req_method not in ("FINGERPRINT", "BOTH"):
        policy_err = "AUTH_MODE_POLICY: النظام يتطلب التحقق ببصمة الهاتف (الإصبع / Face ID)."
    elif effective_mode == "BOTH" and req_method != "BOTH":
        policy_err = "AUTH_MODE_POLICY: النظام يتطلب التحقق بالوجه وبصمة الهاتف معاً."

    if not policy_err and req_method in ("FINGERPRINT", "BOTH") and not device_bio_ok:
        policy_err = "DEVICE_BIOMETRIC_REQUIRED: لم يتم تأكيد بصمة الهاتف (الإصبع / Face ID) بنجاح."

    if policy_err:
        db.add(
            AttendanceLog(
                employee_id=employee.id,
                device_id=device.id,
                punch_type=payload.punch_type,
                server_timestamp=server_time,
                client_timestamp=payload.client_timestamp,
                status="REJECTED",
                rejection_reason=policy_err,
                latitude=payload.latitude,
                longitude=payload.longitude,
                gps_accuracy_meters=payload.gps_accuracy_meters,
                is_mock_location_detected=payload.is_mock_location,
                auth_method=req_method,
                device_biometric_verified=device_bio_ok,
                face_snapshot=saved_snapshot_url,
                client_ip=client_ip,
            )
        )
        db.commit()
        return PunchVerificationResponse(
            success=False,
            status="REJECTED",
            server_timestamp=server_time,
            message=policy_err,
            rejection_reason=policy_err,
            telemetry_details={"auth_method": req_method, "required_mode": effective_mode},
        )

    if req_method == "FINGERPRINT":
        # Fingerprint-only mode: still strictly enforce single-use anti-replay nonce!
        bio_ok, bio_err = BiometricVerifier.consume_nonce_only(db=db, employee=employee, nonce=payload.nonce)
        similarity, liveness_score = None, None
    else:
        if payload.liveness_proof is None:
            bio_ok, bio_err, similarity, liveness_score = (
                False,
                "LIVENESS_PROOF_MISSING: بيانات التحقق من حيوية الوجه مطلوبة.",
                0.0,
                0.0,
            )
        else:
            bio_ok, bio_err, similarity, liveness_score = BiometricVerifier.verify_liveness_and_face(
                db=db,
                employee=employee,
                nonce=payload.nonce,
                captured_embedding=payload.face_embedding,
                liveness_proof=payload.liveness_proof,
                face_snapshot=payload.face_snapshot,
                liveness_frames=payload.liveness_frames,
            )

    if not bio_ok:
        db.add(
            FraudAlert(
                employee_id=employee.id,
                device_id=device.id,
                alert_type="FACE_SPOOF_OR_MISMATCH" if req_method != "FINGERPRINT" else "BIOMETRIC_NONCE_FAILURE",
                severity="CRITICAL" if any(k in (bio_err or "") for k in ("SPOOF", "LIVENESS", "SWAP", "REPLAY")) else "HIGH",
                details={"error": bio_err, "auth_method": req_method, "similarity": similarity, "liveness": liveness_score},
                client_ip=client_ip,
            )
        )
        db.add(
            AttendanceLog(
                employee_id=employee.id,
                device_id=device.id,
                punch_type=payload.punch_type,
                server_timestamp=server_time,
                client_timestamp=payload.client_timestamp,
                status="REJECTED",
                rejection_reason=bio_err,
                latitude=payload.latitude,
                longitude=payload.longitude,
                gps_accuracy_meters=payload.gps_accuracy_meters,
                is_mock_location_detected=payload.is_mock_location,
                auth_method=req_method,
                device_biometric_verified=device_bio_ok,
                face_similarity_score=similarity,
                liveness_score=liveness_score,
                face_snapshot=saved_snapshot_url,
                client_ip=client_ip,
            )
        )
        db.commit()
        return PunchVerificationResponse(
            success=False,
            status="REJECTED",
            server_timestamp=server_time,
            message="فشل التحقق البيومتري." if req_method == "FINGERPRINT" else "فشل التحقق البيومتري من الوجه والحيوية.",
            rejection_reason=bio_err,
            telemetry_details={"auth_method": req_method, "similarity": similarity, "liveness_score": liveness_score},
        )

    # Layer 4 & 5: Geo & Physical Anchors (GPS + Office IP / Rotating QR / Wi-Fi BSSID / BLE Beacon)
    # Also check whether the employee has an APPROVED Mission covering today (allows punching outside geofence,
    # while STILL strictly enforcing Face AI, Hardware Binding, and Anti-Mock GPS).
    active_mission = _get_active_mission_today(db, employee.id, server_time, cfg)
    assigned_branch_ids = _get_employee_assigned_branch_ids(employee)
    assigned_branches = []
    if assigned_branch_ids:
        assigned_branches = (
            db.query(Branch)
            .filter(Branch.id.in_(assigned_branch_ids), Branch.is_active == True)
            .all()
        )
        if not assigned_branches and not active_mission:
            geo_err = "BRANCH_INACTIVE: الفروع المربوط بها الموظف غير نشطة حالياً. يرجى مراجعة إدارة الموارد البشرية."
            db.add(
                AttendanceLog(
                    employee_id=employee.id,
                    branch_id=assigned_branch_ids[0],
                    device_id=device.id,
                    punch_type=payload.punch_type,
                    server_timestamp=server_time,
                    client_timestamp=payload.client_timestamp,
                    status="REJECTED",
                    rejection_reason=geo_err,
                    latitude=payload.latitude,
                    longitude=payload.longitude,
                    gps_accuracy_meters=payload.gps_accuracy_meters,
                    is_mock_location_detected=payload.is_mock_location,
                    face_similarity_score=similarity,
                    liveness_score=liveness_score,
                    face_snapshot=saved_snapshot_url,
                    client_ip=client_ip,
                )
            )
            db.commit()
            return PunchVerificationResponse(
                success=False,
                status="REJECTED",
                server_timestamp=server_time,
                message="الفروع المربوط بها حسابك غير نشطة حالياً.",
                rejection_reason=geo_err,
            )
        branches = assigned_branches
    else:
        branches = db.query(Branch).filter(Branch.is_active == True).all()
        if not branches and not active_mission:
            raise HTTPException(status_code=500, detail="لا توجد فروع مفعلة في النظام.")

    target_branch = None
    best_geo_result = None

    for branch in branches:
        geo_ok, geo_err, dist, flags = GeoVerifier.verify_location(
            user_lat=payload.latitude,
            user_lng=payload.longitude,
            gps_accuracy=payload.gps_accuracy_meters,
            is_mock_location=payload.is_mock_location,
            branch_lat=branch.latitude,
            branch_lng=branch.longitude,
            geofence_radius=branch.radius_meters,
            client_wifi_bssid=payload.wifi_bssid,
            branch_allowed_bssids=branch.allowed_wifi_bssids,
            client_beacon_uuid=payload.beacon_uuid,
            branch_allowed_beacons=branch.allowed_beacon_uuids,
            client_ip=client_ip,
            branch_allowed_public_ips=branch.allowed_public_ips,
            qr_token=payload.qr_token,
            branch_code=branch.code,
            branch_qr_secret=branch.qr_secret,
            branch_require_qr=bool(branch.require_qr_code),
            max_gps_accuracy=float(cfg["MAX_GPS_ACCURACY_THRESHOLD_METERS"]),
            require_physical_anchor=bool(cfg["REQUIRE_WIFI_OR_BEACON"]),
            qr_rotation_seconds=int(cfg["QR_ROTATION_SECONDS"]),
        )
        if geo_ok:
            target_branch = branch
            best_geo_result = (geo_ok, geo_err, dist, flags)
            break
        elif best_geo_result is None or dist < best_geo_result[2]:
            target_branch = branch
            best_geo_result = (geo_ok, geo_err, dist, flags)

    if best_geo_result is not None:
        geo_ok, geo_err, distance_m, flags = best_geo_result
        if not geo_ok and assigned_branches and geo_err and not payload.is_mock_location:
            names_str = "، ".join(b.name for b in assigned_branches)
            label = "الفرع المخصص" if len(assigned_branches) == 1 else "الفروع المخصصة"
            geo_err = f"[{label}: {names_str}] {geo_err}"
    else:
        geo_ok = False
        geo_err = "MOCK_GPS_DETECTED: تم رصد تطبيق تزييف موقع." if payload.is_mock_location else "NO_BRANCH_CONFIGURED"
        distance_m = None
        flags = {"wifi_matched": False, "beacon_matched": False, "office_ip_matched": False, "qr_matched": False}

    # Approved Mission waives geofence / physical-anchor requirements, NEVER Fake/Mock GPS
    mission_waived = False
    if not geo_ok and active_mission and not payload.is_mock_location:
        geo_ok = True
        mission_waived = True

    # Layer 5.5: Server-Side Anti-GPS-Spoofing Risk Engine (Android / iOS / Web)
    spoof_blocked = False
    spoof_score = 0
    spoof_reasons = []
    spoof_details = {}
    if bool(cfg.get("STRICT_ANTI_SPOOF_ENABLED", True)) and (geo_ok or payload.is_mock_location):
        recent_logs = (
            db.query(AttendanceLog)
            .filter(
                AttendanceLog.employee_id == employee.id,
                AttendanceLog.server_timestamp >= (server_time - timedelta(hours=24)),
            )
            .order_by(AttendanceLog.server_timestamp.desc())
            .limit(10)
            .all()
        )

        # Cross-Branch IP Conflict Trap (detects Damietta office IP used to punch at الحفرة!)
        other_branch_ip_match = None
        shared_ip_other_branch = None
        clean_ip = (client_ip or "").strip()
        is_routable_ip = False
        if clean_ip and clean_ip.lower() not in ("127.0.0.1", "::1", "localhost", "testclient"):
            try:
                import ipaddress as _ipmod
                _ip_obj = _ipmod.ip_address(clean_ip)
                is_routable_ip = not (_ip_obj.is_private or _ip_obj.is_loopback or _ip_obj.is_reserved)
            except ValueError:
                is_routable_ip = False

        if is_routable_ip and target_branch is not None:
            other_branches = (
                db.query(Branch)
                .filter(Branch.is_active == True, Branch.id != target_branch.id)
                .all()
            )
            for ob in other_branches:
                if _ip_matches_allowed(clean_ip, ob.allowed_public_ips):
                    other_branch_ip_match = ob.name
                    break

            if not other_branch_ip_match and not flags.get("office_ip_matched"):
                other_ip_log = (
                    db.query(AttendanceLog)
                    .options(joinedload(AttendanceLog.branch))
                    .filter(
                        AttendanceLog.client_ip == clean_ip,
                        AttendanceLog.branch_id != None,
                        AttendanceLog.branch_id != target_branch.id,
                        AttendanceLog.status == "APPROVED",
                        AttendanceLog.server_timestamp >= (server_time - timedelta(hours=12)),
                    )
                    .order_by(AttendanceLog.server_timestamp.desc())
                    .first()
                )
                if other_ip_log and other_ip_log.branch:
                    shared_ip_other_branch = other_ip_log.branch.name

        spoof_blocked, spoof_score, spoof_reasons, spoof_msg, spoof_details = GeoAntiSpoofEngine.evaluate(
            user_lat=payload.latitude,
            user_lng=payload.longitude,
            gps_accuracy=payload.gps_accuracy_meters,
            is_mock_location=payload.is_mock_location,
            distance_to_branch=distance_m,
            anchor_flags=flags,
            client_platform=payload.client_platform or "unknown",
            gps_altitude=payload.gps_altitude,
            gps_speed=payload.gps_speed,
            gps_fix_timestamp_ms=payload.gps_fix_timestamp_ms,
            gps_samples=payload.gps_samples,
            device_security_flags=payload.device_security_flags,
            recent_logs=recent_logs,
            client_ip=clean_ip,
            other_branch_ip_match=other_branch_ip_match,
            shared_ip_other_branch=shared_ip_other_branch,
            server_time=server_time,
            min_real_distance_meters=float(cfg.get("MIN_REAL_DISTANCE_METERS", 1.0)),
            impossible_travel_max_kmh=float(cfg.get("IMPOSSIBLE_TRAVEL_MAX_KMH", 150.0)),
            max_risk_score=int(cfg.get("MAX_SPOOF_RISK_SCORE", 60)),
            block_web_without_anchor=bool(cfg.get("BLOCK_WEB_WITHOUT_QR_OR_IP", False)),
        )
        # Never waive spoof detection even if employee has an approved mission!
        if spoof_blocked:
            geo_ok = False
            mission_waived = False
            geo_err = spoof_msg

    # Layer 5.6: GeoIP vs Branch Location comparison (catches broadband/Wi-Fi or VPN spoofing across cities/governorates)
    geoip_info = None
    if (
        geo_ok
        and not mission_waived
        and target_branch is not None
        and bool(cfg.get("GEOIP_CHECK_ENABLED", True))
        and not flags.get("office_ip_matched")
        and not flags.get("qr_matched")
    ):
        geoip_ok, geoip_err, geoip_info = verify_ip_geo_against_branch(
            client_ip=client_ip,
            branch_lat=target_branch.latitude,
            branch_lng=target_branch.longitude,
            max_distance_km=float(cfg.get("GEOIP_MAX_DISTANCE_KM", 120.0)),
            block_proxy_vpn=bool(cfg.get("GEOIP_BLOCK_VPN_PROXY", True)),
        )
        if not geoip_ok:
            geo_ok = False
            spoof_blocked = True
            spoof_reasons.append("GEOIP_LOCATION_MISMATCH")
            spoof_details["geoip"] = geoip_info
            geo_err = geoip_err

    # Layer 5.7: Cell Tower ID verification (catches Fake GPS even on 4G/5G mobile data!)
    cell_info = extract_cell_tower(payload.cell_tower, payload.device_security_flags)
    if (
        geo_ok
        and not mission_waived
        and target_branch is not None
        and cell_info is not None
        and bool(cfg.get("CELL_TOWER_CHECK_ENABLED", True))
    ):
        cell_ok, cell_err, cell_details = verify_cell_tower_against_branch(
            db=db,
            cell=cell_info,
            target_branch=target_branch,
            max_distance_km=float(cfg.get("CELL_TOWER_MAX_DISTANCE_KM", 15.0)),
            opencellid_api_key=str(cfg.get("OPENCELLID_API_KEY") or ""),
        )
        if not cell_ok:
            geo_ok = False
            spoof_blocked = True
            spoof_reasons.append("CELL_TOWER_MISMATCH")
            spoof_details["cell_tower"] = cell_details
            geo_err = cell_err

    if not geo_ok:
        is_spoof_event = bool(payload.is_mock_location or spoof_blocked)
        db.add(
            FraudAlert(
                employee_id=employee.id,
                device_id=device.id,
                alert_type="GPS_SPOOF_DETECTED" if spoof_blocked else ("MOCK_OR_LOCATION_TAMPERING" if payload.is_mock_location else "LOCATION_OUT_OF_BOUNDS"),
                severity="CRITICAL" if is_spoof_event else "MEDIUM",
                details={
                    "error": geo_err,
                    "distance_meters": distance_m,
                    "is_mock": is_spoof_event,
                    "risk_score": spoof_score,
                    "risk_reasons": spoof_reasons,
                    "spoof_details": spoof_details,
                    "client_platform": payload.client_platform,
                    "client_ip": client_ip,
                    "wifi_bssid": payload.wifi_bssid,
                },
                client_ip=client_ip,
            )
        )
        db.add(
            AttendanceLog(
                employee_id=employee.id,
                branch_id=target_branch.id if target_branch else None,
                device_id=device.id,
                punch_type=payload.punch_type,
                server_timestamp=server_time,
                client_timestamp=payload.client_timestamp,
                status="REJECTED",
                rejection_reason=geo_err,
                latitude=payload.latitude,
                longitude=payload.longitude,
                gps_accuracy_meters=payload.gps_accuracy_meters,
                distance_to_branch_meters=distance_m,
                is_mock_location_detected=is_spoof_event,
                auth_method=req_method,
                device_biometric_verified=device_bio_ok,
                face_similarity_score=similarity,
                liveness_score=liveness_score,
                face_snapshot=saved_snapshot_url,
                wifi_bssid_detected=payload.wifi_bssid,
                wifi_bssid_verified=flags["wifi_matched"],
                beacon_uuid_detected=payload.beacon_uuid,
                beacon_verified=flags["beacon_matched"],
                office_ip_verified=flags["office_ip_matched"],
                qr_verified=flags["qr_matched"],
                client_ip=client_ip,
            )
        )
        db.commit()
        return PunchVerificationResponse(
            success=False,
            status="REJECTED",
            server_timestamp=server_time,
            message="فشل التحقق من الموقع الجغرافي أو التواجد داخل مقر الشركة.",
            rejection_reason=geo_err,
            telemetry_details={
                "distance_meters": distance_m,
                "is_mock_location": payload.is_mock_location,
                "wifi_verified": flags["wifi_matched"],
                "office_ip_verified": flags["office_ip_matched"],
                "qr_verified": flags["qr_matched"],
            },
        )

    # ALL LAYERS PASSED: Record Approved Attendance Punch!
    approved_log = AttendanceLog(
        employee_id=employee.id,
        branch_id=target_branch.id if target_branch else None,
        device_id=device.id,
        punch_type=payload.punch_type,
        server_timestamp=server_time,
        client_timestamp=payload.client_timestamp,
        status="APPROVED",
        rejection_reason=None,
        latitude=payload.latitude,
        longitude=payload.longitude,
        gps_accuracy_meters=payload.gps_accuracy_meters,
        distance_to_branch_meters=distance_m,
        is_mock_location_detected=False,
        wifi_bssid_detected=payload.wifi_bssid,
        wifi_bssid_verified=flags["wifi_matched"],
        beacon_uuid_detected=payload.beacon_uuid,
        beacon_verified=flags["beacon_matched"],
        office_ip_verified=flags["office_ip_matched"],
        qr_verified=flags["qr_matched"],
        auth_method=req_method,
        device_biometric_verified=device_bio_ok,
        face_similarity_score=similarity,
        liveness_score=liveness_score,
        face_snapshot=saved_snapshot_url,
        active_liveness_verified=(req_method in ("FACE", "BOTH")),
        device_integrity_verified=True,
        client_ip=client_ip,
    )
    db.add(approved_log)
    if cell_info is not None and target_branch is not None and not mission_waived:
        learn_branch_cell_tower(db, cell_info, target_branch)
    db.commit()
    db.refresh(approved_log)

    punch_ar = "الحضور" if payload.punch_type == "CHECK_IN" else "الانصراف"
    mission_label = (active_mission.location_name or active_mission.request_subtype) if active_mission else None
    success_msg = (
        f"تم اعتماد {punch_ar} بنجاح (مأمورية معتمدة: {mission_label})."
        if mission_waived
        else f"تم اعتماد {punch_ar} بنجاح."
    )

    return PunchVerificationResponse(
        success=True,
        status="APPROVED",
        punch_id=approved_log.id,
        employee_name=employee.full_name,
        server_timestamp=server_time,
        message=success_msg,
        telemetry_details={
            "branch": target_branch.name if target_branch else "مأمورية خارجية",
            "distance_meters": distance_m,
            "spoof_risk_score": spoof_score,
            "auth_method": req_method,
            "auth_method_ar": AUTH_METHOD_LABELS_AR.get(req_method, req_method),
            "device_biometric_verified": device_bio_ok,
            "face_similarity": similarity,
            "liveness_score": liveness_score,
            "wifi_verified": flags["wifi_matched"],
            "office_ip_verified": flags["office_ip_matched"],
            "qr_verified": flags["qr_matched"],
            "approved_mission": mission_label,
            "mission_waived_geofence": mission_waived,
        },
    )


@router.post(
    "/my-logs",
    dependencies=[Depends(limit_requests("my_attendance_logs", max_requests=60, window_seconds=60))],
)
def get_my_attendance_logs(payload: EmployeeAttendanceHistoryQuery, db: Session = Depends(get_db)):
    """
    Returns the authenticated employee's own attendance punch history, monthly summary,
    and rich per-punch details (time, branch, distance, auth method, face score, status, rejection reason).
    """
    import secrets

    device = db.query(Device).filter(Device.device_fingerprint == payload.device_fingerprint.strip()).first()
    if not device:
        raise HTTPException(status_code=404, detail="الجهاز غير مسجل بعد.")
    if device.is_blocked or not device.is_trusted:
        raise HTTPException(status_code=403, detail="هذا الهاتف غير مصرح له بالوصول.")
    if device.device_token_hash:
        if not payload.device_token or not secrets.compare_digest(
            hash_secret_token(payload.device_token), device.device_token_hash
        ):
            raise HTTPException(status_code=403, detail="مفتاح توثيق الجهاز غير صالح.")

    emp = (
        db.query(Employee)
        .filter(Employee.bound_device_id == device.id, Employee.is_active == True)
        .first()
    )
    if not emp:
        raise HTTPException(status_code=404, detail="هذا الهاتف غير مربوط بأي موظف نشط حالياً.")

    cfg = get_runtime_settings(db)
    tz_offset = int(cfg.get("TIMEZONE_OFFSET_HOURS", 2))
    work_start_str = str(cfg.get("WORK_START_TIME", "09:00"))
    late_grace = int(cfg.get("LATE_GRACE_MINUTES", 15))
    try:
        ws_h, ws_m = [int(x) for x in work_start_str.split(":")]
    except Exception:
        ws_h, ws_m = 9, 0
    late_cutoff_mins = ws_h * 60 + ws_m + late_grace

    now_local = datetime.now(timezone.utc) + timedelta(hours=tz_offset)
    target_month = payload.month or now_local.strftime("%Y-%m")
    year, mon = [int(x) for x in target_month.split("-")]
    month_start_local = datetime(year, mon, 1, 0, 0, 0, tzinfo=timezone.utc)
    if mon == 12:
        month_end_local = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    else:
        month_end_local = datetime(year, mon + 1, 1, 0, 0, 0, tzinfo=timezone.utc)

    start_utc = (month_start_local - timedelta(hours=tz_offset)).replace(tzinfo=None)
    end_utc = (month_end_local - timedelta(hours=tz_offset)).replace(tzinfo=None)

    rows = (
        db.query(AttendanceLog)
        .options(joinedload(AttendanceLog.branch))
        .filter(
            AttendanceLog.employee_id == emp.id,
            AttendanceLog.server_timestamp >= start_utc,
            AttendanceLog.server_timestamp < end_utc,
        )
        .order_by(AttendanceLog.server_timestamp.desc())
        .limit(payload.limit)
        .all()
    )

    # Compute daily stats (first approved CHECK_IN & last approved CHECK_OUT per local date)
    day_checkins: dict[str, datetime] = {}
    day_checkouts: dict[str, datetime] = {}
    for log in rows:
        if log.status != "APPROVED":
            continue
        ts_utc = log.server_timestamp.replace(tzinfo=timezone.utc) if log.server_timestamp.tzinfo is None else log.server_timestamp
        ts_loc = ts_utc + timedelta(hours=tz_offset)
        d_str = ts_loc.strftime("%Y-%m-%d")
        if log.punch_type == "CHECK_IN":
            if d_str not in day_checkins or ts_loc < day_checkins[d_str]:
                day_checkins[d_str] = ts_loc
        elif log.punch_type == "CHECK_OUT":
            if d_str not in day_checkouts or ts_loc > day_checkouts[d_str]:
                day_checkouts[d_str] = ts_loc

    total_work_minutes = 0.0
    total_late_minutes = 0
    late_days = 0
    for d_str, cin in day_checkins.items():
        cin_mins = cin.hour * 60 + cin.minute
        if cin_mins > late_cutoff_mins:
            late_days += 1
            total_late_minutes += cin_mins - (ws_h * 60 + ws_m)
        if d_str in day_checkouts and day_checkouts[d_str] > cin:
            total_work_minutes += (day_checkouts[d_str] - cin).total_seconds() / 60.0

    serialized = []
    approved_count = 0
    rejected_count = 0
    for log in rows:
        if log.status == "APPROVED":
            approved_count += 1
        else:
            rejected_count += 1
        ts_utc = log.server_timestamp.replace(tzinfo=timezone.utc) if log.server_timestamp.tzinfo is None else log.server_timestamp
        ts_loc = ts_utc + timedelta(hours=tz_offset)
        d_str = ts_loc.strftime("%Y-%m-%d")
        is_late = False
        late_mins = 0
        if log.status == "APPROVED" and log.punch_type == "CHECK_IN" and day_checkins.get(d_str) == ts_loc:
            cin_mins = ts_loc.hour * 60 + ts_loc.minute
            if cin_mins > late_cutoff_mins:
                is_late = True
                late_mins = cin_mins - (ws_h * 60 + ws_m)

        method = (log.auth_method or "FACE").upper()
        serialized.append({
            "id": log.id,
            "punch_type": log.punch_type,
            "punch_type_ar": "حضور" if log.punch_type == "CHECK_IN" else "انصراف",
            "status": log.status,
            "status_ar": "معتمدة" if log.status == "APPROVED" else "مرفوضة",
            "rejection_reason": log.rejection_reason,
            "local_date": d_str,
            "local_time": ts_loc.strftime("%H:%M:%S"),
            "local_time_short": ts_loc.strftime("%I:%M %p"),
            "server_timestamp": ts_utc.isoformat(),
            "branch_name": log.branch.name if log.branch else "خارج الفرع / مأمورية",
            "auth_method": method,
            "auth_method_ar": AUTH_METHOD_LABELS_AR.get(method, method),
            "device_biometric_verified": bool(log.device_biometric_verified),
            "face_similarity_score": round(float(log.face_similarity_score), 4) if log.face_similarity_score is not None else None,
            "liveness_score": round(float(log.liveness_score), 4) if log.liveness_score is not None else None,
            "distance_to_branch_meters": round(float(log.distance_to_branch_meters), 1) if log.distance_to_branch_meters is not None else None,
            "gps_accuracy_meters": round(float(log.gps_accuracy_meters), 1) if log.gps_accuracy_meters is not None else None,
            "latitude": log.latitude,
            "longitude": log.longitude,
            "wifi_bssid_verified": bool(log.wifi_bssid_verified),
            "office_ip_verified": bool(log.office_ip_verified),
            "qr_verified": bool(log.qr_verified),
            "beacon_verified": bool(log.beacon_verified),
            "is_late": is_late,
            "late_minutes": late_mins,
        })

    return {
        "month": target_month,
        "today_date": now_local.strftime("%Y-%m-%d"),
        "employee": {
            "employee_code": emp.employee_code,
            "full_name": emp.full_name,
            "department": emp.department or "العام",
            "punch_auth_mode": _get_effective_punch_auth_mode(emp, cfg),
        },
        "summary": {
            "total_punches": len(serialized),
            "approved_count": approved_count,
            "rejected_count": rejected_count,
            "days_present": len(day_checkins),
            "total_work_hours": round(total_work_minutes / 60.0, 2),
            "late_days": late_days,
            "total_late_minutes": int(total_late_minutes),
        },
        "logs": serialized,
    }
