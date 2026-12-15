from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import app
from app.models import AdminUser, AttendanceLog, DailyTask, Device, Employee
from app.security.auth import generate_device_token, hash_password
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


client = TestClient(app)


def _admin_headers() -> dict:
    res = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "TestAdminPassword123!"},
    )
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


@pytest.fixture(autouse=True)
def setup_tasks_db():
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

    mgr_raw_tok, mgr_tok_hash = generate_device_token()
    emp1_raw_tok, emp1_tok_hash = generate_device_token()
    emp2_raw_tok, emp2_tok_hash = generate_device_token()

    dev_mgr = Device(
        id="dev-mgr",
        device_fingerprint="fp-manager-device-001",
        device_token_hash=mgr_tok_hash,
        device_model="iPhone 15",
        os_name="ios",
        os_version="18.0",
        is_trusted=True,
        is_blocked=False,
    )
    dev_emp1 = Device(
        id="dev-emp1",
        device_fingerprint="fp-emp1-device-001",
        device_token_hash=emp1_tok_hash,
        device_model="Samsung S24",
        os_name="android",
        os_version="14",
        is_trusted=True,
        is_blocked=False,
    )
    dev_emp2 = Device(
        id="dev-emp2",
        device_fingerprint="fp-emp2-device-002",
        device_token_hash=emp2_tok_hash,
        device_model="Pixel 8",
        os_name="android",
        os_version="14",
        is_trusted=True,
        is_blocked=False,
    )
    db.add_all([dev_mgr, dev_emp1, dev_emp2])
    db.flush()

    mgr = Employee(
        id="emp-mgr",
        employee_code="MGR-01",
        full_name="أحمد المدير",
        email="mgr@example.com",
        department="الهندسة",
        bound_device_id=dev_mgr.id,
        is_active=True,
    )
    db.add(mgr)
    db.flush()

    emp1 = Employee(
        id="emp-1",
        employee_code="EMP-01",
        full_name="محمد علي",
        email="emp1@example.com",
        department="الهندسة",
        bound_device_id=dev_emp1.id,
        manager_id=mgr.id,
        is_active=True,
    )
    emp2 = Employee(
        id="emp-2",
        employee_code="EMP-02",
        full_name="سارة حسن",
        email="emp2@example.com",
        department="الهندسة",
        bound_device_id=dev_emp2.id,
        manager_id=mgr.id,
        is_active=True,
    )
    db.add_all([emp1, emp2])

    # Both emp1 and emp2 checked in today
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add_all([
        AttendanceLog(
            employee_id=emp1.id,
            punch_type="CHECK_IN",
            server_timestamp=now_utc,
            client_timestamp=now_utc,
            status="APPROVED",
            latitude=30.0444,
            longitude=31.2357,
            gps_accuracy_meters=10.0,
        ),
        AttendanceLog(
            employee_id=emp2.id,
            punch_type="CHECK_IN",
            server_timestamp=now_utc,
            client_timestamp=now_utc,
            status="APPROVED",
            latitude=30.0444,
            longitude=31.2357,
            gps_accuracy_meters=10.0,
        ),
    ])
    db.commit()
    db.close()

    yield {
        "mgr_fp": "fp-manager-device-001",
        "mgr_tok": mgr_raw_tok,
        "emp1_fp": "fp-emp1-device-001",
        "emp1_tok": emp1_raw_tok,
        "emp2_fp": "fp-emp2-device-002",
        "emp2_tok": emp2_raw_tok,
    }

    Base.metadata.drop_all(bind=test_engine)
    if prev_override is not None:
        app.dependency_overrides[get_db] = prev_override
    else:
        app.dependency_overrides.pop(get_db, None)


def test_employee_create_list_update_delete_and_past_lock(setup_tasks_db):
    creds = setup_tasks_db

    # Invalid time range rejected
    bad = client.post(
        "/api/v1/tasks/create",
        json={
            "device_fingerprint": creds["emp1_fp"],
            "device_token": creds["emp1_tok"],
            "from_time": "14:00",
            "to_time": "13:00",
            "title": "مهمة بوقت خاطئ",
        },
    )
    assert bad.status_code == 400

    # Create valid task 1
    r1 = client.post(
        "/api/v1/tasks/create",
        json={
            "device_fingerprint": creds["emp1_fp"],
            "device_token": creds["emp1_tok"],
            "from_time": "09:00",
            "to_time": "11:30",
            "title": "مراجعة عقود العملاء",
            "details": "تمت مراجعة 5 عقود وإرسال الملاحظات",
            "status": "COMPLETED",
        },
    )
    assert r1.status_code == 200, r1.text
    task1 = r1.json()["task"]
    assert task1["duration_minutes"] == 150
    assert task1["status"] == "COMPLETED"
    assert task1["created_at_local"]

    # Create valid task 2
    r2 = client.post(
        "/api/v1/tasks/create",
        json={
            "device_fingerprint": creds["emp1_fp"],
            "device_token": creds["emp1_tok"],
            "from_time": "12:00",
            "to_time": "13:00",
            "title": "اجتماع الفريق اليومي",
            "status": "IN_PROGRESS",
        },
    )
    assert r2.status_code == 200
    task2 = r2.json()["task"]

    # List my tasks
    my = client.post(
        "/api/v1/tasks/my-tasks",
        json={"device_fingerprint": creds["emp1_fp"], "device_token": creds["emp1_tok"]},
    )
    assert my.status_code == 200
    body = my.json()
    assert body["today_summary"]["count"] == 2
    assert body["today_summary"]["total_minutes"] == 210
    assert body["today_summary"]["total_hours"] == 3.5

    # Update today's task
    upd = client.put(
        f"/api/v1/tasks/{task2['id']}",
        json={
            "device_fingerprint": creds["emp1_fp"],
            "device_token": creds["emp1_tok"],
            "status": "COMPLETED",
            "to_time": "13:30",
        },
    )
    assert upd.status_code == 200
    assert upd.json()["task"]["duration_minutes"] == 90
    assert upd.json()["task"]["status"] == "COMPLETED"

    # Past-day task cannot be edited or deleted by employee
    db = TestingSessionLocal()
    yesterday = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
    old_task = DailyTask(
        employee_id="emp-1",
        task_date=yesterday,
        from_time="09:00",
        to_time="10:00",
        duration_minutes=60,
        title="مهمة قديمة",
        status="COMPLETED",
    )
    db.add(old_task)
    db.commit()
    old_id = old_task.id
    db.close()

    edit_old = client.put(
        f"/api/v1/tasks/{old_id}",
        json={"device_fingerprint": creds["emp1_fp"], "device_token": creds["emp1_tok"], "title": "تعديل غير مسموح"},
    )
    assert edit_old.status_code == 403

    del_old = client.post(
        f"/api/v1/tasks/{old_id}/delete",
        json={"device_fingerprint": creds["emp1_fp"], "device_token": creds["emp1_tok"]},
    )
    assert del_old.status_code == 403

    # Delete today's task succeeds
    del_ok = client.post(
        f"/api/v1/tasks/{task2['id']}/delete",
        json={"device_fingerprint": creds["emp1_fp"], "device_token": creds["emp1_tok"]},
    )
    assert del_ok.status_code == 200


def test_manager_and_admin_review_missing_report_and_excel(setup_tasks_db):
    creds = setup_tasks_db

    # emp1 logs a task; emp2 checked in but did NOT log any task
    r = client.post(
        "/api/v1/tasks/create",
        json={
            "device_fingerprint": creds["emp1_fp"],
            "device_token": creds["emp1_tok"],
            "from_time": "10:00",
            "to_time": "12:00",
            "title": "تطوير شاشة التقارير",
            "status": "COMPLETED",
        },
    )
    assert r.status_code == 200
    task_id = r.json()["task"]["id"]

    # Direct manager fetches team tasks & sees emp2 in missing_employees (with checked_in=True)
    team = client.post(
        "/api/v1/tasks/team-tasks",
        json={"device_fingerprint": creds["mgr_fp"], "device_token": creds["mgr_tok"]},
    )
    assert team.status_code == 200, team.text
    tdata = team.json()
    assert tdata["is_manager"] is True
    assert len(tdata["tasks"]) == 1
    assert len(tdata["missing_employees"]) == 1
    assert tdata["missing_employees"][0]["employee_code"] == "EMP-02"
    assert tdata["missing_employees"][0]["checked_in"] is True

    # Direct manager reviews emp1's task
    mrev = client.post(
        f"/api/v1/tasks/team/{task_id}/review",
        json={
            "device_fingerprint": creds["mgr_fp"],
            "device_token": creds["mgr_tok"],
            "manager_rating": 5,
            "manager_comment": "مجهود ممتاز يا محمد",
        },
    )
    assert mrev.status_code == 200, mrev.text
    assert mrev.json()["task"]["manager_rating"] == 5
    assert mrev.json()["task"]["reviewed_by_role"] == "MANAGER"

    # Non-manager (emp2) cannot review emp1's task
    unauth = client.post(
        f"/api/v1/tasks/team/{task_id}/review",
        json={
            "device_fingerprint": creds["emp2_fp"],
            "device_token": creds["emp2_tok"],
            "manager_rating": 1,
            "manager_comment": "غير مصرح",
        },
    )
    assert unauth.status_code == 403

    # Admin lists tasks & sees emp2 in missing_employees
    headers = _admin_headers()
    adm = client.get("/api/v1/admin/tasks", headers=headers)
    assert adm.status_code == 200, adm.text
    adata = adm.json()
    assert adata["summary"]["total_tasks"] == 1
    assert adata["summary"]["missing_today_count"] == 1
    assert adata["missing_employees"][0]["employee_code"] == "EMP-02"

    # Admin updates review
    arev = client.post(
        f"/api/v1/admin/tasks/{task_id}/review",
        headers=headers,
        json={"manager_rating": 4, "manager_comment": "تمت المراجعة من الإدارة"},
    )
    assert arev.status_code == 200
    assert arev.json()["task"]["manager_rating"] == 4
    assert arev.json()["task"]["reviewed_by_role"] == "ADMIN"

    # Admin exports Excel
    xls = client.get("/api/v1/admin/tasks/export-excel", headers=headers)
    assert xls.status_code == 200
    assert "spreadsheetml" in xls.headers["content-type"]
    assert xls.content[:2] == b"PK"  # Valid XLSX zip header

    # Admin deletes task
    ad = client.delete(f"/api/v1/admin/tasks/{task_id}", headers=headers)
    assert ad.status_code == 200

