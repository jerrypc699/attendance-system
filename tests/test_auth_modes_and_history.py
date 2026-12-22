from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import app
from app.models import AdminUser, Branch, Device, Employee
from app.security.auth import generate_device_token, hash_password
from app.security.rate_limiter import rate_limiter
from app.settings_store import update_runtime_settings

TEST_DATABASE_URL = "sqlite:///:memory:"
test_engine = create_engine(
    TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


client = TestClient(app)


def _admin_headers() -> dict:
    res = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "TestAdminPassword123!"},
    )
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


@pytest.fixture(autouse=True)
def setup_auth_mode_db():
    prev_override = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = override_get_db
    rate_limiter.reset()
    Base.metadata.create_all(bind=test_engine)
    db = TestingSessionLocal()

    db.add(
        AdminUser(
            username="admin",
            password_hash=hash_password("TestAdminPassword123!"),
            full_name="HR Admin",
            role="superadmin",
            is_active=True,
        )
    )

    branch = Branch(
        name="المقر الرئيسي",
        code="HQ",
        latitude=30.0444,
        longitude=31.2357,
        radius_meters=200,
        allowed_wifi_bssids=[],
        allowed_beacon_uuids=[],
        allowed_public_ips=[],
        require_qr_code=False,
        is_active=True,
    )
    db.add(branch)
    db.flush()

    raw_tok, tok_hash = generate_device_token()
    dev = Device(
        device_fingerprint="fp-biometric-device-0001",
        device_token_hash=tok_hash,
        device_model="Pixel 9",
        os_name="android",
        os_version="15",
        is_trusted=True,
        is_blocked=False,
    )
    db.add(dev)
    db.flush()

    emp = Employee(
        employee_code="EMP-900",
        full_name="أحمد محمود",
        email="emp900@test.local",
        department="التقنية",
        branch_id=branch.id,
        allowed_branch_ids=[branch.id],
        bound_device_id=dev.id,
        is_face_enrolled=True,
        face_embedding=[0.5, 0.5, 0.5, 0.5],
        face_model_version="legacy_test",
        is_active=True,
    )
    db.add(emp)
    db.commit()

    # Disable Server AI & physical anchor in unit test mode so we can test legacy face + fingerprint flows cleanly
    update_runtime_settings(
        db,
        {
            "REQUIRE_SERVER_FACE_AI": False,
            "REQUIRE_WIFI_OR_BEACON": False,
            "PREVENT_DUPLICATE_PUNCH": True,
            "PUNCH_AUTH_MODE": "FACE",
            "STRICT_ANTI_SPOOF_ENABLED": False,
        },
    )

    ctx = {
        "fp": "fp-biometric-device-0001",
        "token": raw_tok,
        "emp_code": "EMP-900",
    }
    db.close()
    yield ctx

    Base.metadata.drop_all(bind=test_engine)
    if prev_override is not None:
        app.dependency_overrides[get_db] = prev_override
    else:
        app.dependency_overrides.pop(get_db, None)


def _get_challenge(ctx):
    res = client.post(
        "/api/v1/attendance/challenge",
        json={
            "employee_code": ctx["emp_code"],
            "device_fingerprint": ctx["fp"],
            "device_token": ctx["token"],
        },
    )
    assert res.status_code == 200, res.text
    return res.json()


def test_fingerprint_only_mode_and_replay_protection(setup_auth_mode_db):
    ctx = setup_auth_mode_db
    headers = _admin_headers()

    # Set system mode to FINGERPRINT
    res = client.post("/api/v1/admin/settings", headers=headers, json={"PUNCH_AUTH_MODE": "FINGERPRINT"})
    assert res.status_code == 200
    assert (res.json().get("settings") or res.json())["PUNCH_AUTH_MODE"] == "FINGERPRINT"

    # Device session reports FINGERPRINT mode
    sess = client.post("/api/v1/attendance/device-session", json={"device_fingerprint": ctx["fp"], "device_token": ctx["token"]})
    assert sess.status_code == 200
    assert sess.json()["punch_auth_mode"] == "FINGERPRINT"

    # Attempt FACE-only punch -> must be rejected by policy
    ch1 = _get_challenge(ctx)
    r_reject = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": ctx["emp_code"],
            "punch_type": "CHECK_IN",
            "nonce": ch1["nonce"],
            "device_fingerprint": ctx["fp"],
            "device_token": ctx["token"],
            "auth_method": "FACE",
            "face_embedding": [0.5, 0.5, 0.5, 0.5],
            "liveness_proof": {"actions_performed": ch1["expected_actions"], "liveness_score": 0.95},
            "latitude": 30.0444,
            "longitude": 31.2357,
            "gps_accuracy_meters": 10.0,
            "is_mock_location": False,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )
    assert r_reject.status_code == 200
    assert r_reject.json()["success"] is False
    assert "AUTH_MODE_POLICY" in r_reject.json()["rejection_reason"]

    # Attempt FINGERPRINT with device_biometric_verified=False -> rejected
    r_nobio = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": ctx["emp_code"],
            "punch_type": "CHECK_IN",
            "nonce": ch1["nonce"],
            "device_fingerprint": ctx["fp"],
            "device_token": ctx["token"],
            "auth_method": "FINGERPRINT",
            "device_biometric_verified": False,
            "latitude": 30.0444,
            "longitude": 31.2357,
            "gps_accuracy_meters": 10.0,
            "is_mock_location": False,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )
    assert r_nobio.json()["success"] is False
    assert "DEVICE_BIOMETRIC_REQUIRED" in r_nobio.json()["rejection_reason"]

    # Valid FINGERPRINT punch -> APPROVED
    r_ok = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": ctx["emp_code"],
            "punch_type": "CHECK_IN",
            "nonce": ch1["nonce"],
            "device_fingerprint": ctx["fp"],
            "device_token": ctx["token"],
            "auth_method": "FINGERPRINT",
            "device_biometric_verified": True,
            "device_biometric_type": "native_local_auth",
            "latitude": 30.0444,
            "longitude": 31.2357,
            "gps_accuracy_meters": 10.0,
            "is_mock_location": False,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["success"] is True
    assert r_ok.json()["telemetry_details"]["auth_method"] == "FINGERPRINT"
    assert r_ok.json()["telemetry_details"]["device_biometric_verified"] is True

    # Replay same nonce for CHECK_OUT -> REJECTED (REPLAY_ATTACK_DETECTED)
    r_replay = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": ctx["emp_code"],
            "punch_type": "CHECK_OUT",
            "nonce": ch1["nonce"],
            "device_fingerprint": ctx["fp"],
            "device_token": ctx["token"],
            "auth_method": "FINGERPRINT",
            "device_biometric_verified": True,
            "latitude": 30.0444,
            "longitude": 31.2357,
            "gps_accuracy_meters": 10.0,
            "is_mock_location": False,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )
    assert r_replay.json()["success"] is False
    assert "REPLAY_ATTACK_DETECTED" in r_replay.json()["rejection_reason"]


def test_both_mode_and_my_attendance_history(setup_auth_mode_db):
    ctx = setup_auth_mode_db
    headers = _admin_headers()

    # Set system mode to BOTH
    client.post("/api/v1/admin/settings", headers=headers, json={"PUNCH_AUTH_MODE": "BOTH"})

    # Fingerprint-only is rejected in BOTH mode
    ch1 = _get_challenge(ctx)
    r_fp_only = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": ctx["emp_code"],
            "punch_type": "CHECK_IN",
            "nonce": ch1["nonce"],
            "device_fingerprint": ctx["fp"],
            "device_token": ctx["token"],
            "auth_method": "FINGERPRINT",
            "device_biometric_verified": True,
            "latitude": 30.0444,
            "longitude": 31.2357,
            "gps_accuracy_meters": 10.0,
            "is_mock_location": False,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )
    assert r_fp_only.json()["success"] is False
    assert "AUTH_MODE_POLICY" in r_fp_only.json()["rejection_reason"]

    # BOTH (Fingerprint + Face) succeeds
    r_both = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": ctx["emp_code"],
            "punch_type": "CHECK_IN",
            "nonce": ch1["nonce"],
            "device_fingerprint": ctx["fp"],
            "device_token": ctx["token"],
            "auth_method": "BOTH",
            "device_biometric_verified": True,
            "face_embedding": [0.5, 0.5, 0.5, 0.5],
            "liveness_proof": {"actions_performed": ch1["expected_actions"], "liveness_score": 0.95},
            "latitude": 30.0444,
            "longitude": 31.2357,
            "gps_accuracy_meters": 10.0,
            "is_mock_location": False,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )
    assert r_both.status_code == 200
    assert r_both.json()["success"] is True
    assert r_both.json()["telemetry_details"]["auth_method"] == "BOTH"

    # Switch to ANY and punch CHECK_OUT with FINGERPRINT
    client.post("/api/v1/admin/settings", headers=headers, json={"PUNCH_AUTH_MODE": "ANY"})
    ch2 = _get_challenge(ctx)
    r_out = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": ctx["emp_code"],
            "punch_type": "CHECK_OUT",
            "nonce": ch2["nonce"],
            "device_fingerprint": ctx["fp"],
            "device_token": ctx["token"],
            "auth_method": "FINGERPRINT",
            "device_biometric_verified": True,
            "latitude": 30.0444,
            "longitude": 31.2357,
            "gps_accuracy_meters": 10.0,
            "is_mock_location": False,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )
    assert r_out.json()["success"] is True

    # Query employee's own attendance history (/api/v1/attendance/my-logs)
    hist_res = client.post(
        "/api/v1/attendance/my-logs",
        json={"device_fingerprint": ctx["fp"], "device_token": ctx["token"]},
    )
    assert hist_res.status_code == 200, hist_res.text
    hist = hist_res.json()
    assert hist["summary"]["days_present"] == 1
    assert hist["summary"]["approved_count"] == 2
    assert hist["summary"]["rejected_count"] == 1
    assert len(hist["logs"]) == 3
    assert hist["logs"][0]["punch_type"] == "CHECK_OUT"
    assert hist["logs"][0]["auth_method"] == "FINGERPRINT"
    assert hist["logs"][0]["auth_method_ar"] == "بصمة الهاتف"
    assert hist["logs"][1]["punch_type"] == "CHECK_IN"
    assert hist["logs"][1]["auth_method"] == "BOTH"
    assert hist["logs"][1]["auth_method_ar"] == "الوجه + بصمة الهاتف"
    assert hist["logs"][1]["branch_name"] == "المقر الرئيسي"


def test_camera_less_activation_auto_switches_to_fingerprint_and_punches(setup_auth_mode_db):
    headers = _admin_headers()

    # Keep system default as FACE + REQUIRE_SERVER_FACE_AI=True to prove camera-less phones still activate automatically
    client.post(
        "/api/v1/admin/settings",
        headers=headers,
        json={"PUNCH_AUTH_MODE": "FACE", "REQUIRE_SERVER_FACE_AI": True},
    )

    # Create a new employee with default (FACE) policy
    create_res = client.post(
        "/api/v1/admin/employees",
        headers=headers,
        json={
            "employee_code": "EMP-NOCAM1",
            "full_name": "محمود بدون كاميرا",
            "email": "nocam1@test.local",
            "department": "التشغيل",
        },
    )
    assert create_res.status_code == 201, create_res.text

    # Generate HR activation code
    act_res = client.post("/api/v1/admin/employees/EMP-NOCAM1/generate-activation-code", headers=headers)
    assert act_res.status_code == 200, act_res.text
    act_code = act_res.json()["activation_code"]

    # Before activation: requires_activation_code=True, is_activated=False
    st_before = client.get("/api/v1/attendance/status/EMP-NOCAM1")
    assert st_before.status_code == 200
    assert st_before.json()["is_activated"] is False
    assert st_before.json()["requires_activation_code"] is True

    # Activate from a phone with no camera (no face_image sent)
    fp = "fp-nocam-device-0001"
    enroll_res = client.post(
        "/api/v1/attendance/enroll-mobile",
        json={
            "employee_code": "EMP-NOCAM1",
            "activation_code": act_code,
            "device_fingerprint": fp,
            "device_model": "Rugged Phone NoCam",
            "os_name": "android",
            "os_version": "13",
            "face_image": None,
            "skip_face_enrollment": True,
            "no_camera_detected": True,
        },
    )
    assert enroll_res.status_code == 200, enroll_res.text
    ed = enroll_res.json()
    assert ed["success"] is True
    assert ed["is_activated"] is True
    assert ed["is_face_enrolled"] is False
    assert ed["punch_auth_mode"] == "FINGERPRINT"
    dev_token = ed["device_token"]
    assert dev_token

    # Status & Device Session both reflect activated + FINGERPRINT mode
    st_after = client.get("/api/v1/attendance/status/EMP-NOCAM1").json()
    assert st_after["is_activated"] is True
    assert st_after["is_face_enrolled"] is False
    assert st_after["requires_activation_code"] is False
    assert st_after["punch_auth_mode"] == "FINGERPRINT"

    sess_res = client.post(
        "/api/v1/attendance/device-session",
        json={"device_fingerprint": fp, "device_token": dev_token},
    )
    assert sess_res.status_code == 200, sess_res.text
    assert sess_res.json()["is_activated"] is True
    assert sess_res.json()["punch_auth_mode"] == "FINGERPRINT"

    # Re-activation attempt must be rejected
    again = client.post(
        "/api/v1/attendance/enroll-mobile",
        json={
            "employee_code": "EMP-NOCAM1",
            "activation_code": act_code,
            "device_fingerprint": "fp-attacker-0002",
            "skip_face_enrollment": True,
            "no_camera_detected": True,
        },
    )
    assert again.status_code == 400

    # Punch CHECK_IN immediately using FINGERPRINT mode (no camera needed!)
    ch = client.post(
        "/api/v1/attendance/challenge",
        json={"employee_code": "EMP-NOCAM1", "device_fingerprint": fp, "device_token": dev_token},
    )
    assert ch.status_code == 200, ch.text
    punch_res = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": "EMP-NOCAM1",
            "punch_type": "CHECK_IN",
            "nonce": ch.json()["nonce"],
            "device_fingerprint": fp,
            "device_token": dev_token,
            "auth_method": "FINGERPRINT",
            "device_biometric_verified": True,
            "latitude": 30.0444,
            "longitude": 31.2357,
            "gps_accuracy_meters": 10.0,
            "is_mock_location": False,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )
    assert punch_res.status_code == 200, punch_res.text
    assert punch_res.json()["success"] is True

    # Admin employee list shows is_activated=True, is_face_enrolled=False, punch_auth_mode=FINGERPRINT
    emp_list = client.get("/api/v1/admin/employees", headers=headers).json()
    nocam_emp = next(e for e in emp_list if e["employee_code"] == "EMP-NOCAM1")
    assert nocam_emp["is_activated"] is True
    assert nocam_emp["is_face_enrolled"] is False
    assert nocam_emp["punch_auth_mode"] == "FINGERPRINT"


