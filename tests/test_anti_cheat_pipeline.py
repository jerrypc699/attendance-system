import base64
import io
from datetime import datetime, timezone

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import AdminUser, Branch, Device, Employee, SystemSetting
from app.security.auth import generate_device_token, hash_password
from app.security.face_ai import FaceAIEngine
from app.security.qr_verifier import RotatingQRVerifier
from app.security.rate_limiter import rate_limiter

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


app.dependency_overrides[get_db] = override_get_db
client = TestClient(app)


def _admin_headers() -> dict:
    res = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "TestAdminPassword123!"},
    )
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


@pytest.fixture(autouse=True)
def setup_database():
    rate_limiter.reset()
    Base.metadata.create_all(bind=test_engine)
    db = TestingSessionLocal()

    # Seed Admin User
    db.add(
        AdminUser(
            username="admin",
            password_hash=hash_password("TestAdminPassword123!"),
            full_name="Test HR Admin",
            role="superadmin",
            is_active=True,
        )
    )

    # Configure test runtime settings (vector fallback enabled for deterministic unit tests; AI tested directly too)
    db.add(SystemSetting(key="REQUIRE_SERVER_FACE_AI", value=False))
    db.add(SystemSetting(key="REQUIRE_WIFI_OR_BEACON", value=True))
    db.add(SystemSetting(key="PREVENT_DUPLICATE_PUNCH", value=True))

    # Branch with GPS + Wi-Fi BSSID + Office Public IP + Rotating QR Secret
    branch = Branch(
        id="branch-1",
        name="Cairo HQ Branch",
        code="CAI-01",
        latitude=30.0444,
        longitude=31.2357,
        radius_meters=80,
        allowed_wifi_bssids=["00:14:22:01:23:45"],
        allowed_beacon_uuids=["e2c56db5-dffb-48d2-b060-d0f5a71096e0"],
        allowed_public_ips=["197.50.10.25"],
        qr_secret="super_secret_branch_qr_key_for_tests_0123456789abcdef",
        require_qr_code=False,
        is_active=True,
    )
    db.add(branch)

    raw_token, token_hash = generate_device_token()
    device = Device(
        id="dev-1",
        device_fingerprint="sha256_hardware_fingerprint_employee_1",
        device_token_hash=token_hash,
        device_model="Samsung Galaxy S24",
        os_name="android",
        os_version="14",
        is_trusted=True,
    )
    db.add(device)

    rng = np.random.RandomState(42)
    sample_face = rng.randn(512).astype(np.float32)
    sample_face = (sample_face / np.linalg.norm(sample_face)).tolist()

    emp = Employee(
        id="emp-1",
        employee_code="EMP-1001",
        full_name="Ahmed Mostafa",
        email="ahmed@company.com",
        bound_device_id="dev-1",
        face_embedding=sample_face,
        face_model_version="legacy_512",
        is_face_enrolled=True,
        is_active=True,
    )
    db.add(emp)
    db.commit()
    db.close()

    yield {"device_token": raw_token, "enrolled_face": sample_face}

    Base.metadata.drop_all(bind=test_engine)


def test_admin_endpoints_require_authentication_and_face_vector_removed():
    """Verify all admin routes reject unauthenticated access and legacy /face-vector leak is gone."""
    assert client.get("/api/v1/admin/employees").status_code == 401
    assert client.get("/api/v1/admin/attendance-logs").status_code == 401
    assert client.post("/api/v1/admin/settings", json={"FACE_SIMILARITY_THRESHOLD": 0.1}).status_code == 401

    headers = _admin_headers()
    assert client.get("/api/v1/admin/employees", headers=headers).status_code == 200
    # Legacy insecure face-vector leak endpoint must no longer exist
    assert client.get("/api/v1/admin/employees/EMP-1001/face-vector", headers=headers).status_code == 404


def test_happy_path_punch_in_and_check_out_with_duplicate_guard(setup_database):
    """Test check-in, duplicate check-in block, then valid check-out + CSV report export."""
    dev_token = setup_database["device_token"]
    face_vec = setup_database["enrolled_face"]

    # 1. Request challenge with flexible employee code ('1001' -> 'EMP-1001')
    ch = client.post(
        "/api/v1/attendance/challenge",
        json={
            "employee_code": "1001",
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
            "device_token": dev_token,
        },
    )
    assert ch.status_code == 200
    ch_data = ch.json()

    # 2. Valid CHECK_IN using Office Public IP (proves iPhone PWA physical anchor works!)
    res_in = client.post(
        "/api/v1/attendance/punch",
        headers={"CF-Connecting-IP": "197.50.10.25"},
        json={
            "employee_code": "EMP-1001",
            "punch_type": "CHECK_IN",
            "nonce": ch_data["nonce"],
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
            "device_token": dev_token,
            "face_embedding": face_vec,
            "liveness_proof": {"actions_performed": ch_data["expected_actions"], "liveness_score": 0.96},
            "latitude": 30.04441,
            "longitude": 31.23571,
            "gps_accuracy_meters": 8.0,
            "is_mock_location": False,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )
    assert res_in.status_code == 200
    data_in = res_in.json()
    assert data_in["success"] is True
    assert data_in["telemetry_details"]["office_ip_verified"] is True

    # 3. Duplicate CHECK_IN must be blocked
    ch2 = client.post(
        "/api/v1/attendance/challenge",
        json={
            "employee_code": "EMP-1001",
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
            "device_token": dev_token,
        },
    ).json()
    dup = client.post(
        "/api/v1/attendance/punch",
        headers={"CF-Connecting-IP": "197.50.10.25"},
        json={
            "employee_code": "EMP-1001",
            "punch_type": "CHECK_IN",
            "nonce": ch2["nonce"],
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
            "device_token": dev_token,
            "face_embedding": face_vec,
            "liveness_proof": {"actions_performed": ch2["expected_actions"], "liveness_score": 0.96},
            "latitude": 30.04441,
            "longitude": 31.23571,
            "gps_accuracy_meters": 8.0,
            "is_mock_location": False,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    ).json()
    assert dup["success"] is False
    assert "DUPLICATE_CHECK_IN" in dup["rejection_reason"]

    # 4. Valid CHECK_OUT using Rotating Entrance QR Code (works on iPhone & Android!)
    headers = _admin_headers()
    qr_res = client.get("/api/v1/admin/branches/CAI-01/qr-token", headers=headers)
    assert qr_res.status_code == 200
    qr_token = qr_res.json()["qr_token"]

    res_out = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": "EMP-1001",
            "punch_type": "CHECK_OUT",
            "nonce": ch2["nonce"],
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
            "device_token": dev_token,
            "face_embedding": face_vec,
            "liveness_proof": {"actions_performed": ch2["expected_actions"], "liveness_score": 0.96},
            "latitude": 30.04441,
            "longitude": 31.23571,
            "gps_accuracy_meters": 8.0,
            "is_mock_location": False,
            "qr_token": qr_token,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    ).json()
    assert res_out["success"] is True
    assert res_out["telemetry_details"]["qr_verified"] is True

    # 5. Executive 4-sheet Excel (.xlsx) report & CSV export both work for authenticated admin
    from openpyxl import load_workbook
    xlsx_res = client.get("/api/v1/admin/reports/export", headers=headers)
    assert xlsx_res.status_code == 200
    assert "spreadsheetml.sheet" in xlsx_res.headers["content-type"]
    wb = load_workbook(io.BytesIO(xlsx_res.content))
    assert len(wb.sheetnames) == 4
    ws_daily = wb.worksheets[0]
    assert ws_daily["D7"].value == "Ahmed Mostafa"
    assert ws_daily["L7"].value == "حضور مكتمل"

    csv_res = client.get("/api/v1/admin/reports/export?format=csv", headers=headers)
    assert csv_res.status_code == 200
    assert "Ahmed Mostafa" in csv_res.text


def test_device_token_anti_spoofing(setup_database):
    """Even with matching device_fingerprint, forged or missing device_token must be blocked; valid device auto-logs in."""
    dev_token = setup_database["device_token"]

    # Auto device-session recognition works for genuine bound phone
    ok_sess = client.post(
        "/api/v1/attendance/device-session",
        json={
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
            "device_token": dev_token,
        },
    )
    assert ok_sess.status_code == 200
    assert ok_sess.json()["employee_code"] == "EMP-1001"
    assert ok_sess.json()["is_face_enrolled"] is True

    # Auto device-session rejects forged token
    bad_sess = client.post(
        "/api/v1/attendance/device-session",
        json={
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
            "device_token": "forged_token",
        },
    )
    assert bad_sess.status_code == 403

    res_missing = client.post(
        "/api/v1/attendance/challenge",
        json={
            "employee_code": "EMP-1001",
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
        },
    )
    assert res_missing.status_code == 403
    assert "DEVICE_TOKEN_MISSING" in res_missing.json()["detail"]

    res_forged = client.post(
        "/api/v1/attendance/challenge",
        json={
            "employee_code": "EMP-1001",
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
            "device_token": "forged_attacker_token",
        },
    )
    assert res_forged.status_code == 403
    assert "DEVICE_TOKEN_INVALID" in res_forged.json()["detail"]


def test_activation_code_onboarding_blocks_unauthorized_takeover():
    """HR creates employee -> gets single-use activation code -> wrong code blocked, valid code enrolls & issues token."""
    headers = _admin_headers()
    create_res = client.post(
        "/api/v1/admin/employees",
        headers=headers,
        json={
            "employee_code": "EMP-5050",
            "full_name": "Kareem Tarek",
            "email": "kareem@company.com",
            "department": "Engineering",
        },
    )
    assert create_res.status_code == 201
    act_code = create_res.json()["activation_code"]
    assert act_code.startswith("ACT-")

    rng = np.random.RandomState(99)
    vec = (rng.randn(128).astype(np.float32))
    vec = (vec / np.linalg.norm(vec)).tolist()

    # Wrong activation code -> rejected 403
    bad = client.post(
        "/api/v1/attendance/enroll-mobile",
        json={
            "employee_code": "EMP-5050",
            "activation_code": "ACT-WRONG1",
            "device_fingerprint": "kareem_real_hw_fp_99999",
            "face_embedding": vec,
            "liveness_score": 0.98,
        },
    )
    assert bad.status_code == 403

    # Valid activation code -> succeeds & returns server device_token
    good = client.post(
        "/api/v1/attendance/enroll-mobile",
        json={
            "employee_code": "EMP-5050",
            "activation_code": act_code,
            "device_fingerprint": "kareem_real_hw_fp_99999",
            "face_embedding": vec,
            "liveness_score": 0.98,
        },
    )
    assert good.status_code == 200
    body = good.json()
    assert body["success"] is True
    assert len(body["device_token"]) >= 24

    # Re-enrollment attempt must be rejected
    again = client.post(
        "/api/v1/attendance/enroll-mobile",
        json={
            "employee_code": "EMP-5050",
            "activation_code": act_code,
            "device_fingerprint": "attacker_phone_fp_12345",
            "face_embedding": vec,
            "liveness_score": 0.98,
        },
    )
    assert again.status_code == 400


def test_anti_cheat_attacks_blocked(setup_database):
    """Verify Mock GPS, Out-of-Geofence, Low Liveness, Ceiling Image, and Replay Attack all fail."""
    dev_token = setup_database["device_token"]
    face_vec = setup_database["enrolled_face"]

    def _get_ch():
        r = client.post(
            "/api/v1/attendance/challenge",
            json={
                "employee_code": "EMP-1001",
                "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
                "device_token": dev_token,
            },
        )
        assert r.status_code == 200
        return r.json()

    # 1. Mock GPS
    c1 = _get_ch()
    r1 = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": "EMP-1001",
            "punch_type": "CHECK_IN",
            "nonce": c1["nonce"],
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
            "device_token": dev_token,
            "face_embedding": face_vec,
            "liveness_proof": {"actions_performed": c1["expected_actions"], "liveness_score": 0.95},
            "latitude": 30.0444,
            "longitude": 31.2357,
            "gps_accuracy_meters": 5.0,
            "is_mock_location": True,
            "wifi_bssid": "00:14:22:01:23:45",
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    ).json()
    assert r1["success"] is False and "MOCK_GPS_DETECTED" in r1["rejection_reason"]

    # 2. Out of geofence
    c2 = _get_ch()
    r2 = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": "EMP-1001",
            "punch_type": "CHECK_IN",
            "nonce": c2["nonce"],
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
            "device_token": dev_token,
            "face_embedding": face_vec,
            "liveness_proof": {"actions_performed": c2["expected_actions"], "liveness_score": 0.95},
            "latitude": 30.0900,
            "longitude": 31.3000,
            "gps_accuracy_meters": 10.0,
            "is_mock_location": False,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    ).json()
    assert r2["success"] is False and "GEOFENCE_EXCEEDED" in r2["rejection_reason"]

    # 3. Low passive liveness
    c3 = _get_ch()
    r3 = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": "EMP-1001",
            "punch_type": "CHECK_IN",
            "nonce": c3["nonce"],
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
            "device_token": dev_token,
            "face_embedding": face_vec,
            "liveness_proof": {"actions_performed": c3["expected_actions"], "liveness_score": 0.35},
            "latitude": 30.0444,
            "longitude": 31.2357,
            "gps_accuracy_meters": 8.0,
            "is_mock_location": False,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    ).json()
    assert r3["success"] is False and "PASSIVE_LIVENESS_FAILED" in r3["rejection_reason"]

    # 4. Ceiling / blank image rejected by real YuNet Face Detector!
    ceiling_img = Image.new("RGB", (240, 240), color=(220, 220, 220))
    buf = io.BytesIO()
    ceiling_img.save(buf, format="JPEG")
    ceiling_b64 = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()

    c4 = _get_ch()
    r4 = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": "EMP-1001",
            "punch_type": "CHECK_IN",
            "nonce": c4["nonce"],
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
            "device_token": dev_token,
            "face_embedding": face_vec,
            "face_snapshot": ceiling_b64,
            "liveness_proof": {"actions_performed": c4["expected_actions"], "liveness_score": 0.96},
            "latitude": 30.0444,
            "longitude": 31.2357,
            "gps_accuracy_meters": 8.0,
            "is_mock_location": False,
            "wifi_bssid": "00:14:22:01:23:45",
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    ).json()
    assert r4["success"] is False and "NO_FACE_DETECTED" in r4["rejection_reason"]

    # 5. Replay attack on consumed nonce c4
    r5 = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": "EMP-1001",
            "punch_type": "CHECK_IN",
            "nonce": c4["nonce"],
            "device_fingerprint": "sha256_hardware_fingerprint_employee_1",
            "device_token": dev_token,
            "face_embedding": face_vec,
            "liveness_proof": {"actions_performed": c4["expected_actions"], "liveness_score": 0.96},
            "latitude": 30.0444,
            "longitude": 31.2357,
            "gps_accuracy_meters": 8.0,
            "is_mock_location": False,
            "wifi_bssid": "00:14:22:01:23:45",
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    ).json()
    assert r5["success"] is False and "REPLAY_ATTACK_DETECTED" in r5["rejection_reason"]


def test_real_opencv_ai_models_and_qr_verifier_work():
    """Verify real YuNet + SFace ONNX models load & reject blank images, and QR verifier catches forgery."""
    assert FaceAIEngine.is_available() is True

    blank = Image.new("RGB", (320, 320), color=(210, 210, 210))
    buf = io.BytesIO()
    blank.save(buf, format="JPEG")
    b64 = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()

    ok, err, vec, _ = FaceAIEngine.enroll_from_image(b64, passive_threshold=0.55)
    assert ok is False
    assert "NO_FACE_DETECTED" in (err or "")
    assert vec is None

    # Rotating QR HMAC verification
    secret = "branch_secret_1234567890"
    tok = RotatingQRVerifier.generate_token("HQ-01", secret, rotation_seconds=20)
    ok_qr, _ = RotatingQRVerifier.verify_token(tok["qr_token"], "HQ-01", secret, rotation_seconds=20)
    assert ok_qr is True

    bad_qr, reason = RotatingQRVerifier.verify_token(tok["qr_token"] + "x", "HQ-01", secret, rotation_seconds=20)
    assert bad_qr is False and reason == "QR_FORGED"


def test_pwa_and_static_endpoints_served():
    """Verify Dashboard, Mobile PWA, Service Worker, Manifest, Icons, and Health endpoints return 200."""
    assert client.get("/health").status_code == 200
    assert client.get("/dashboard").status_code == 200
    assert client.get("/mobile").status_code == 200
    assert client.get("/manifest.json").status_code == 200
    assert client.get("/sw.js").status_code == 200
    assert client.get("/icons/icon-192.png").status_code == 200
    assert client.get("/icons/icon-512.png").status_code == 200
    assert client.get("/kiosk/CAI-01").status_code == 200


def test_hr_requests_leaves_permissions_missions_and_excel(setup_database):
    """End-to-end verification of Leaves (balance deduct/refund), Permissions, Approved Missions waiving geofence (but still blocking Mock GPS), and 4-sheet Excel."""
    from datetime import timedelta
    from openpyxl import load_workbook

    dev_token = setup_database["device_token"]
    face_vec = setup_database["enrolled_face"]
    fp = "sha256_hardware_fingerprint_employee_1"
    headers = _admin_headers()

    today_local = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%d")
    tomorrow_local = (datetime.now(timezone.utc) + timedelta(hours=2) + timedelta(days=1)).strftime("%Y-%m-%d")
    day_after_local = (datetime.now(timezone.utc) + timedelta(hours=2) + timedelta(days=2)).strftime("%Y-%m-%d")

    # 1. Forged device_token is blocked (403)
    bad = client.post(
        "/api/v1/requests/my-summary",
        json={"device_fingerprint": fp, "device_token": "forged_token_xyz"},
    )
    assert bad.status_code == 403

    # 2. Employee submits 2-day Annual Leave & cancels it
    sub1 = client.post(
        "/api/v1/requests/submit",
        json={
            "device_fingerprint": fp,
            "device_token": dev_token,
            "request_category": "LEAVE",
            "request_subtype": "ANNUAL",
            "start_date": tomorrow_local,
            "end_date": day_after_local,
            "reason": "ظروف عائلية",
        },
    )
    assert sub1.status_code == 201, sub1.text
    req1_id = sub1.json()["request"]["id"]
    assert sub1.json()["request"]["days_count"] == 2.0

    c_res = client.post(
        f"/api/v1/requests/{req1_id}/cancel",
        json={"device_fingerprint": fp, "device_token": dev_token},
    )
    assert c_res.status_code == 200

    # 3. Employee submits 2-day Annual Leave -> Admin approves -> balance drops 21 -> 19 -> Admin deletes -> refunds to 21!
    sub2 = client.post(
        "/api/v1/requests/submit",
        json={
            "device_fingerprint": fp,
            "device_token": dev_token,
            "request_category": "LEAVE",
            "request_subtype": "ANNUAL",
            "start_date": tomorrow_local,
            "end_date": day_after_local,
            "reason": "إجازة سنوية",
        },
    )
    assert sub2.status_code == 201
    req2_id = sub2.json()["request"]["id"]

    rev = client.post(
        f"/api/v1/admin/requests/{req2_id}/review",
        headers=headers,
        json={"decision": "APPROVED", "admin_notes": "بالتوفيق"},
    )
    assert rev.status_code == 200
    assert rev.json()["request"]["employee_annual_balance"] == 19.0

    del_res = client.delete(f"/api/v1/admin/requests/{req2_id}", headers=headers)
    assert del_res.status_code == 200

    summ = client.post("/api/v1/requests/my-summary", json={"device_fingerprint": fp, "device_token": dev_token})
    assert summ.status_code == 200
    assert summ.json()["balances"]["annual"] == 21.0

    # 4. Admin creates an approved 1-day Casual Leave for tomorrow + Late Arrival Permission for today
    lv_res = client.post(
        "/api/v1/admin/requests",
        headers=headers,
        json={
            "employee_code": "EMP-1001",
            "request_category": "LEAVE",
            "request_subtype": "CASUAL",
            "start_date": tomorrow_local,
            "end_date": tomorrow_local,
            "reason": "ظرف طارئ",
            "auto_approve": True,
        },
    )
    assert lv_res.status_code == 201
    assert lv_res.json()["request"]["employee_casual_balance"] == 5.0

    perm_res = client.post(
        "/api/v1/admin/requests",
        headers=headers,
        json={
            "employee_code": "EMP-1001",
            "request_category": "PERMISSION",
            "request_subtype": "LATE_ARRIVAL",
            "start_date": today_local,
            "from_time": "09:00",
            "to_time": "10:00",
            "reason": "إذن تأخير صباحي",
            "auto_approve": True,
        },
    )
    assert perm_res.status_code == 201
    assert perm_res.json()["request"]["duration_minutes"] == 60

    # 5. Employee submits External Mission for today -> Admin approves -> Punch 10km outside branch SUCCEEDS!
    miss_sub = client.post(
        "/api/v1/requests/submit",
        json={
            "device_fingerprint": fp,
            "device_token": dev_token,
            "request_category": "MISSION",
            "request_subtype": "EXTERNAL_MISSION",
            "start_date": today_local,
            "end_date": today_local,
            "location_name": "مقر العميل - التجمع الخامس",
            "reason": "اجتماع تسليم",
        },
    )
    assert miss_sub.status_code == 201
    miss_id = miss_sub.json()["request"]["id"]
    assert client.post(
        f"/api/v1/admin/requests/{miss_id}/review",
        headers=headers,
        json={"decision": "APPROVED"},
    ).status_code == 200

    # Verify device-session reflects active_mission_today
    sess = client.post("/api/v1/attendance/device-session", json={"device_fingerprint": fp, "device_token": dev_token})
    assert sess.status_code == 200
    assert sess.json()["active_mission_today"]["location"] == "مقر العميل - التجمع الخامس"

    # Punch far outside branch geofence (no office IP, no QR, no Wi-Fi) -> APPROVED via mission!
    ch = client.post(
        "/api/v1/attendance/challenge",
        json={"employee_code": "EMP-1001", "device_fingerprint": fp, "device_token": dev_token},
    ).json()
    mission_punch = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": "EMP-1001",
            "punch_type": "CHECK_IN",
            "nonce": ch["nonce"],
            "device_fingerprint": fp,
            "device_token": dev_token,
            "face_embedding": face_vec,
            "liveness_proof": {"actions_performed": ch["expected_actions"], "liveness_score": 0.96},
            "latitude": 30.0900,
            "longitude": 31.3000,
            "gps_accuracy_meters": 10.0,
            "is_mock_location": False,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    ).json()
    assert mission_punch["success"] is True, mission_punch
    assert mission_punch["telemetry_details"]["mission_waived_geofence"] is True
    assert mission_punch["telemetry_details"]["approved_mission"] == "مقر العميل - التجمع الخامس"

    # 6. Even WITH an approved mission, Fake/Mock GPS MUST STILL BE BLOCKED!
    ch_mock = client.post(
        "/api/v1/attendance/challenge",
        json={"employee_code": "EMP-1001", "device_fingerprint": fp, "device_token": dev_token},
    ).json()
    mock_punch = client.post(
        "/api/v1/attendance/punch",
        json={
            "employee_code": "EMP-1001",
            "punch_type": "CHECK_OUT",
            "nonce": ch_mock["nonce"],
            "device_fingerprint": fp,
            "device_token": dev_token,
            "face_embedding": face_vec,
            "liveness_proof": {"actions_performed": ch_mock["expected_actions"], "liveness_score": 0.96},
            "latitude": 30.0900,
            "longitude": 31.3000,
            "gps_accuracy_meters": 10.0,
            "is_mock_location": True,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    ).json()
    assert mock_punch["success"] is False
    assert "MOCK_GPS_DETECTED" in mock_punch["rejection_reason"]

    # 7. Verify 4-sheet Excel report integrates approved leaves, permissions, missions & balances!
    xlsx_res = client.get("/api/v1/admin/reports/export", headers=headers)
    assert xlsx_res.status_code == 200
    wb = load_workbook(io.BytesIO(xlsx_res.content))
    assert wb.sheetnames == [
        "الحضور اليومي (مجمّع)",
        "ملخص الموظفين (الرواتب)",
        "السجل التفصيلي والتدقيق",
        "الإجازات والأذونات والمأموريات",
    ]
    # Sheet 1 contains both the approved leave day (tomorrow) and today's mission punch
    ws1_statuses = [wb.worksheets[0][f"L{r}"].value for r in range(7, 12) if wb.worksheets[0][f"L{r}"].value]
    assert any("إجازة عارضة معتمدة" in s for s in ws1_statuses), ws1_statuses
    assert any("(مأمورية)" in s for s in ws1_statuses), ws1_statuses

    # Sheet 2 Payroll Summary shows 1 leave day, 60 permission minutes, 1 mission day, 5.0 remaining casual balance
    ws2 = wb.worksheets[1]
    assert ws2["M5"].value == 1       # أيام إجازات معتمدة
    assert ws2["N5"].value == 60      # دقائق أذونات معتمدة
    assert ws2["O5"].value == 1       # أيام مأموريات معتمدة
    assert ws2["Q5"].value == 5.0     # رصيد عارضة متبقي

    # Sheet 4 lists all HR requests
    ws4 = wb.worksheets[3]
    assert ws4["A5"].value == "EMP-1001"


def test_direct_manager_approval_workflow_no_auto_approve(setup_database):
    """Verify leaves/permissions/missions are NOT auto-approved and must be approved by the employee's direct manager."""
    from datetime import timedelta

    emp_fp = "sha256_hardware_fingerprint_employee_1"
    emp_token = setup_database["device_token"]
    headers = _admin_headers()

    # Seed Direct Manager (EMP-MGR1) and Unrelated Employee (EMP-OTHER) with their own bound phones
    db = TestingSessionLocal()
    mgr_raw_tok, mgr_tok_hash = generate_device_token()
    oth_raw_tok, oth_tok_hash = generate_device_token()
    dev_mgr = Device(id="dev-mgr", device_fingerprint="fp_direct_manager_001", device_token_hash=mgr_tok_hash, device_model="iPhone 15", os_name="ios", os_version="18", is_trusted=True)
    dev_oth = Device(id="dev-oth", device_fingerprint="fp_other_employee_002", device_token_hash=oth_tok_hash, device_model="Pixel 9", os_name="android", os_version="15", is_trusted=True)
    db.add_all([dev_mgr, dev_oth])
    mgr_emp = Employee(id="emp-mgr", employee_code="EMP-MGR1", full_name="Dr. Aziz Manager", email="mgr@company.com", bound_device_id="dev-mgr", is_face_enrolled=True, is_active=True)
    oth_emp = Employee(id="emp-oth", employee_code="EMP-OTHER", full_name="Other Colleague", email="other@company.com", bound_device_id="dev-oth", is_face_enrolled=True, is_active=True)
    db.add_all([mgr_emp, oth_emp])
    db.commit()
    db.close()

    # 1. Self-manager assignment must be rejected (400)
    self_mgr = client.patch("/api/v1/admin/employees/emp-1", headers=headers, json={"manager_id": "emp-1"})
    assert self_mgr.status_code == 400

    # 2. Assign EMP-MGR1 as direct manager of EMP-1001
    assign_res = client.patch("/api/v1/admin/employees/emp-1", headers=headers, json={"manager_id": "emp-mgr"})
    assert assign_res.status_code == 200
    assert assign_res.json()["manager_id"] == "emp-mgr"

    tomorrow_local = (datetime.now(timezone.utc) + timedelta(hours=2) + timedelta(days=1)).strftime("%Y-%m-%d")

    # 3. Admin-created request defaults to PENDING (NO auto-approval!)
    adm_req = client.post(
        "/api/v1/admin/requests",
        headers=headers,
        json={
            "employee_code": "EMP-1001",
            "request_category": "PERMISSION",
            "request_subtype": "EARLY_LEAVE",
            "start_date": tomorrow_local,
            "from_time": "15:00",
            "to_time": "16:30",
        },
    )
    assert adm_req.status_code == 201
    assert adm_req.json()["request"]["status"] == "PENDING"
    assert adm_req.json()["request"]["assigned_manager_id"] == "emp-mgr"

    # 4. Employee submits 2-day Annual Leave -> PENDING routed to Dr. Aziz Manager
    emp_sub = client.post(
        "/api/v1/requests/submit",
        json={
            "device_fingerprint": emp_fp,
            "device_token": emp_token,
            "request_category": "LEAVE",
            "request_subtype": "ANNUAL",
            "start_date": tomorrow_local,
            "end_date": tomorrow_local,
            "reason": "مراجعة شخصية",
        },
    )
    assert emp_sub.status_code == 201
    req_data = emp_sub.json()["request"]
    req_id = req_data["id"]
    assert req_data["status"] == "PENDING"
    assert req_data["assigned_manager_id"] == "emp-mgr"
    assert "Dr. Aziz Manager" in emp_sub.json()["message"]

    # 5. Employee CANNOT approve their own request (403)
    self_app = client.post(
        f"/api/v1/requests/team/{req_id}/review",
        json={"device_fingerprint": emp_fp, "device_token": emp_token, "decision": "APPROVED"},
    )
    assert self_app.status_code == 403

    # 6. Unrelated colleague CANNOT approve another employee's request (403)
    oth_app = client.post(
        f"/api/v1/requests/team/{req_id}/review",
        json={"device_fingerprint": "fp_other_employee_002", "device_token": oth_raw_tok, "decision": "APPROVED"},
    )
    assert oth_app.status_code == 403

    # 7. Direct Manager sees pending requests in team-pending and APPROVES it -> balance drops 21 -> 20!
    team_list = client.post(
        "/api/v1/requests/team-pending",
        json={"device_fingerprint": "fp_direct_manager_001", "device_token": mgr_raw_tok},
    )
    assert team_list.status_code == 200
    assert team_list.json()["is_manager"] is True
    assert team_list.json()["team_pending_count"] == 2

    mgr_app = client.post(
        f"/api/v1/requests/team/{req_id}/review",
        json={
            "device_fingerprint": "fp_direct_manager_001",
            "device_token": mgr_raw_tok,
            "decision": "APPROVED",
            "manager_notes": "موافق بالتوفيق",
        },
    )
    assert mgr_app.status_code == 200, mgr_app.text
    approved_req = mgr_app.json()["request"]
    assert approved_req["status"] == "APPROVED"
    assert approved_req["manager_decision"] == "APPROVED"
    assert approved_req["employee_annual_balance"] == 20.0
    assert "Dr. Aziz Manager" in approved_req["reviewed_by"]
    assert approved_req["manager_notes"] == "موافق بالتوفيق"

    # 8. Monthly Permission Balance Enforcement (set quota = 2.0h = 120m -> approve 90m -> 30m left -> 60m blocked!)
    upd_perm = client.patch("/api/v1/admin/employees/emp-1", headers=headers, json={"monthly_permission_hours": 2.0})
    assert upd_perm.status_code == 200
    assert upd_perm.json()["monthly_permission_hours"] == 2.0

    # Approve the 90-min permission created earlier (15:00 -> 16:30) by Direct Manager
    perm_id = adm_req.json()["request"]["id"]
    p_app = client.post(
        f"/api/v1/requests/team/{perm_id}/review",
        json={"device_fingerprint": "fp_direct_manager_001", "device_token": mgr_raw_tok, "decision": "APPROVED"},
    )
    assert p_app.status_code == 200

    # Employee summary reflects 90 min used, 30 min (0.5h) remaining (if same month)
    # Submitting a 60-min permission in the SAME month as tomorrow_local must be blocked (only 30 min left!)
    over_perm = client.post(
        "/api/v1/requests/submit",
        json={
            "device_fingerprint": emp_fp,
            "device_token": emp_token,
            "request_category": "PERMISSION",
            "request_subtype": "LATE_ARRIVAL",
            "start_date": tomorrow_local,
            "from_time": "09:00",
            "to_time": "10:00",
        },
    )
    assert over_perm.status_code == 400
    assert "رصيد الأذونات الشهري" in over_perm.json()["detail"]

    # Admin employees endpoint exposes monthly permission balances too
    emps_resp = client.get("/api/v1/admin/employees", headers=headers).json()
    emp1_row = next(e for e in emps_resp if e["employee_code"] == "EMP-1001")
    assert emp1_row["monthly_permission_hours"] == 2.0
    assert "remaining_permission_hours_month" in emp1_row


def test_employee_assigned_branch_enforcement(setup_database):
    """
    Verifies linking an employee to a specific branch:
      1. Admin can assign branch_id on PATCH /api/v1/admin/employees/{id}
      2. Employee linked to Branch A is REJECTED when trying to punch at Branch B (even though Branch B is active)
      3. Employee linked to Branch A is APPROVED when punching at Branch A
      4. Unassigning branch_id allows the employee to punch at any active branch (e.g. Branch B)
    """
    sample_face = setup_database["enrolled_face"]
    dev_token = setup_database["device_token"]
    headers = _admin_headers()
    fp = "sha256_hardware_fingerprint_employee_1"

    # This test deliberately teleports one employee across Aswan/Cairo/Alexandria in <1s to test branch assignments.
    client.post("/api/v1/admin/settings", headers=headers, json={"STRICT_ANTI_SPOOF_ENABLED": False})

    # Create a second & third active branch far from Cairo HQ (branch-1)
    br2_res = client.post(
        "/api/v1/admin/branches",
        headers=headers,
        json={
            "name": "Alexandria Branch",
            "code": "ALX-02",
            "latitude": 31.2001,
            "longitude": 29.9187,
            "radius_meters": 100,
            "allowed_wifi_bssids": ["aa:bb:cc:dd:ee:ff"],
        },
    )
    assert br2_res.status_code == 201, br2_res.text
    br2_id = br2_res.json()["id"]

    br3_res = client.post(
        "/api/v1/admin/branches",
        headers=headers,
        json={
            "name": "Aswan Branch",
            "code": "ASW-03",
            "latitude": 24.0889,
            "longitude": 32.8998,
            "radius_meters": 100,
            "allowed_wifi_bssids": ["11:22:33:44:55:66"],
        },
    )
    assert br3_res.status_code == 201, br3_res.text
    br3_id = br3_res.json()["id"]

    # Link EMP-1001 to TWO branches: Cairo HQ (branch-1) AND Alexandria (br2_id)
    upd = client.patch(
        "/api/v1/admin/employees/emp-1",
        headers=headers,
        json={"allowed_branch_ids": ["branch-1", br2_id]},
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["allowed_branch_ids"] == ["branch-1", br2_id]
    assert upd.json()["branch_id"] == "branch-1"

    # List employees should expose allowed_branch_ids and allowed_branches
    emps = client.get("/api/v1/admin/employees", headers=headers).json()
    emp1 = next(e for e in emps if e["id"] == "emp-1")
    assert emp1["allowed_branch_ids"] == ["branch-1", br2_id]
    assert [b["code"] for b in emp1["allowed_branches"]] == ["CAI-01", "ALX-02"]

    def _do_punch(punch_type: str, lat: float, lng: float, bssid: str):
        ch = client.post(
            "/api/v1/attendance/challenge",
            json={"employee_code": "EMP-1001", "device_fingerprint": fp, "device_token": dev_token},
        )
        assert ch.status_code == 200, ch.text
        c_data = ch.json()
        return client.post(
            "/api/v1/attendance/punch",
            json={
                "employee_code": "EMP-1001",
                "punch_type": punch_type,
                "nonce": c_data["nonce"],
                "device_fingerprint": fp,
                "device_token": dev_token,
                "face_embedding": sample_face,
                "liveness_proof": {
                    "actions_performed": c_data["expected_actions"],
                    "motion_timestamp_ms": [100, 350],
                    "liveness_score": 0.96,
                },
                "latitude": lat,
                "longitude": lng,
                "gps_accuracy_meters": 10.0,
                "is_mock_location": False,
                "wifi_bssid": bssid,
                "client_timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    # Attempt CHECK_IN at Aswan Branch (NOT in assigned list) -> MUST BE REJECTED
    res_wrong = _do_punch("CHECK_IN", 24.0889, 32.8998, "11:22:33:44:55:66")
    assert res_wrong.status_code == 200
    body_wrong = res_wrong.json()
    assert body_wrong["status"] == "REJECTED"
    assert "Cairo HQ Branch" in (body_wrong["rejection_reason"] or "")
    assert "Alexandria Branch" in (body_wrong["rejection_reason"] or "")

    # Attempt CHECK_IN at assigned Cairo HQ Branch -> MUST BE APPROVED
    res_right = _do_punch("CHECK_IN", 30.0444, 31.2357, "00:14:22:01:23:45")
    assert res_right.status_code == 200
    body_right = res_right.json()
    assert body_right["status"] == "APPROVED"
    assert body_right["telemetry_details"]["branch"] == "Cairo HQ Branch"

    # Attempt CHECK_OUT at second assigned branch (Alexandria Branch) -> MUST BE APPROVED
    res_second = _do_punch("CHECK_OUT", 31.2001, 29.9187, "aa:bb:cc:dd:ee:ff")
    assert res_second.status_code == 200
    assert res_second.json()["status"] == "APPROVED"
    assert res_second.json()["telemetry_details"]["branch"] == "Alexandria Branch"

    # Clear allowed_branch_ids -> allows punching at ANY active branch (including Aswan)
    upd_any = client.patch("/api/v1/admin/employees/emp-1", headers=headers, json={"allowed_branch_ids": []})
    assert upd_any.status_code == 200
    assert upd_any.json()["allowed_branch_ids"] == []
    assert upd_any.json()["branch_id"] is None

    res_any = _do_punch("CHECK_IN", 24.0889, 32.8998, "11:22:33:44:55:66")
    assert res_any.status_code == 200
    assert res_any.json()["status"] == "APPROVED"
    assert res_any.json()["telemetry_details"]["branch"] == "Aswan Branch"

    # Verify creating a new employee directly with multiple allowed_branch_ids works too
    new_emp = client.post(
        "/api/v1/admin/employees",
        headers=headers,
        json={"employee_code": "EMP-2002", "full_name": "Multi Branch Staff", "allowed_branch_ids": [br2_id, br3_id]},
    )
    assert new_emp.status_code == 201, new_emp.text
    assert new_emp.json()["allowed_branch_ids"] == [br2_id, br3_id]


def test_monthly_performance_ratings_and_permanent_delete(setup_database):
    """Verifies per-month performance ratings (CRUD + history) and permanent employee deletion."""
    headers = _admin_headers()

    # Save different ratings for two different months on emp-1
    r1 = client.put(
        "/api/v1/admin/employees/emp-1/performance",
        headers=headers,
        json={"month": "2026-11", "rating": 0.15, "notes": "أداء جيد في نوفمبر"},
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["rating"] == 0.15

    r2 = client.put(
        "/api/v1/admin/employees/emp-1/performance",
        headers=headers,
        json={"month": "2026-12", "rating": 0.25, "notes": "أداء ممتاز في ديسمبر"},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["rating"] == 0.25

    # Querying employees by month returns that exact month's rating
    emps_nov = client.get("/api/v1/admin/employees?month=2026-11", headers=headers).json()
    emp1_nov = next(e for e in emps_nov if e["id"] == "emp-1")
    assert emp1_nov["performance_month"] == "2026-11"
    assert emp1_nov["monthly_performance_rating"] == 0.15
    assert emp1_nov["has_monthly_rating"] is True

    emps_dec = client.get("/api/v1/admin/employees?month=2026-12", headers=headers).json()
    emp1_dec = next(e for e in emps_dec if e["id"] == "emp-1")
    assert emp1_dec["performance_month"] == "2026-12"
    assert emp1_dec["monthly_performance_rating"] == 0.25

    # History endpoint returns both months newest-first
    hist = client.get("/api/v1/admin/employees/emp-1/performance", headers=headers)
    assert hist.status_code == 200
    recs = hist.json()["records"]
    assert [r["month"] for r in recs] == ["2026-12", "2026-11"]

    # Permanent delete removes the employee completely (including monthly performance records)
    del_res = client.delete("/api/v1/admin/employees/emp-1?permanent=true", headers=headers)
    assert del_res.status_code == 200, del_res.text
    remaining = client.get("/api/v1/admin/employees?include_inactive=true", headers=headers).json()
    assert not any(e["id"] == "emp-1" for e in remaining)

    # List & permanently delete device
    devs = client.get("/api/v1/admin/devices", headers=headers)
    assert devs.status_code == 200, devs.text
    assert any(d["id"] == "dev-1" for d in devs.json())
    del_dev = client.delete("/api/v1/admin/devices/dev-1", headers=headers)
    assert del_dev.status_code == 200, del_dev.text
    assert not any(d["id"] == "dev-1" for d in client.get("/api/v1/admin/devices", headers=headers).json())

    # Permanently delete branch
    del_br = client.delete("/api/v1/admin/branches/branch-1?permanent=true", headers=headers)
    assert del_br.status_code == 200, del_br.text
    assert not any(b["id"] == "branch-1" for b in client.get("/api/v1/admin/branches?include_inactive=true", headers=headers).json())
