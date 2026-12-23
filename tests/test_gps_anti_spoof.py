from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.security.geo_verifier import GeoAntiSpoofEngine


def _empty_anchors():
    return {
        "wifi_matched": False,
        "beacon_matched": False,
        "office_ip_matched": False,
        "qr_matched": False,
    }


def test_blocks_exact_branch_center_zero_meters():
    blocked, score, reasons, msg, _ = GeoAntiSpoofEngine.evaluate(
        user_lat=31.4165,
        user_lng=31.8133,
        gps_accuracy=12.4,
        is_mock_location=False,
        distance_to_branch=0.0,
        anchor_flags=_empty_anchors(),
        client_platform="android",
    )
    assert blocked is True
    assert score >= 60
    assert any(r.startswith("EXACT_BRANCH_CENTER") for r in reasons)
    assert msg and "GPS_SPOOF_DETECTED" in msg


def test_allows_exact_center_when_physical_qr_verified():
    anchors = _empty_anchors()
    anchors["qr_matched"] = True
    blocked, score, _, _, _ = GeoAntiSpoofEngine.evaluate(
        user_lat=31.4165,
        user_lng=31.8133,
        gps_accuracy=12.4,
        is_mock_location=False,
        distance_to_branch=0.0,
        anchor_flags=anchors,
        client_platform="android",
    )
    assert blocked is False
    assert score == 0


def test_frozen_gps_stream_alone_warns_without_false_block():
    samples = [
        {"latitude": 31.4165123, "longitude": 31.8133456, "accuracy": 8.0},
        {"latitude": 31.4165123, "longitude": 31.8133456, "accuracy": 8.0},
    ]
    blocked, score, reasons, _, _ = GeoAntiSpoofEngine.evaluate(
        user_lat=31.4165123,
        user_lng=31.8133456,
        gps_accuracy=8.0,
        is_mock_location=False,
        distance_to_branch=18.5,
        anchor_flags=_empty_anchors(),
        gps_samples=samples,
        client_platform="android",
    )
    assert blocked is False
    assert score == 25
    assert "FROZEN_GPS_STREAM" in reasons


def test_blocks_frozen_gps_stream_combined_with_developer_options():
    samples = [
        {"latitude": 31.4165123, "longitude": 31.8133456, "accuracy": 8.0},
        {"latitude": 31.4165123, "longitude": 31.8133456, "accuracy": 8.0},
    ]
    blocked, score, reasons, _, _ = GeoAntiSpoofEngine.evaluate(
        user_lat=31.4165123,
        user_lng=31.8133456,
        gps_accuracy=8.0,
        is_mock_location=False,
        distance_to_branch=18.5,
        anchor_flags=_empty_anchors(),
        gps_samples=samples,
        device_security_flags={"developer_options_enabled": True},
        client_platform="android",
    )
    assert blocked is True
    assert score >= 60
    assert "FROZEN_GPS_STREAM" in reasons
    assert "DEVELOPER_OPTIONS_ENABLED" in reasons


def test_blocks_impossible_travel_damietta_to_remote_site():
    now = datetime.now(timezone.utc)
    # Previous punch 10 minutes ago in Damietta (~60 km away)
    prev_log = SimpleNamespace(
        latitude=31.4165,
        longitude=31.8133,
        server_timestamp=now - timedelta(minutes=10),
    )
    blocked, score, reasons, msg, details = GeoAntiSpoofEngine.evaluate(
        user_lat=31.9565,
        user_lng=31.8133,
        gps_accuracy=14.2,
        is_mock_location=False,
        distance_to_branch=22.0,
        anchor_flags=_empty_anchors(),
        recent_logs=[prev_log],
        server_time=now,
        client_platform="android",
    )
    assert blocked is True
    assert score >= 85
    assert any(r.startswith("IMPOSSIBLE_TRAVEL") for r in reasons)
    assert details["impossible_travel_km"] > 50
    assert msg and "انتقال جغرافي مستحيل" in msg


def test_blocks_mock_flag_and_emulator_and_webdriver():
    for kwargs in [
        {"is_mock_location": True, "device_security_flags": {}},
        {"is_mock_location": False, "device_security_flags": {"is_emulator": True}},
        {"is_mock_location": False, "device_security_flags": {"is_rooted_or_jailbroken": True}},
        {"is_mock_location": False, "device_security_flags": {"webdriver_detected": True}},
    ]:
        blocked, score, _, _, _ = GeoAntiSpoofEngine.evaluate(
            user_lat=31.4167,
            user_lng=31.8136,
            gps_accuracy=11.3,
            distance_to_branch=25.0,
            anchor_flags=_empty_anchors(),
            client_platform="android",
            **kwargs,
        )
        assert blocked is True
        assert score >= 75


def test_blocks_web_without_anchor_when_policy_enabled():
    blocked, _, reasons, msg, _ = GeoAntiSpoofEngine.evaluate(
        user_lat=31.4167,
        user_lng=31.8136,
        gps_accuracy=14.7,
        is_mock_location=False,
        distance_to_branch=25.0,
        anchor_flags=_empty_anchors(),
        client_platform="web",
        block_web_without_anchor=True,
    )
    assert blocked is True
    assert "WEB_REQUIRES_QR_OR_OFFICE_IP" in reasons
    assert msg and "WEB_ANCHOR_REQUIRED" in msg


def test_allows_normal_real_gps_reading_with_natural_jitter():
    now = datetime.now(timezone.utc)
    samples = [
        {"latitude": 31.416712, "longitude": 31.813605, "accuracy": 14.3},
        {"latitude": 31.416734, "longitude": 31.813621, "accuracy": 11.8},
    ]
    blocked, score, reasons, msg, _ = GeoAntiSpoofEngine.evaluate(
        user_lat=31.416734,
        user_lng=31.813621,
        gps_accuracy=11.8,
        is_mock_location=False,
        distance_to_branch=27.4,
        anchor_flags=_empty_anchors(),
        gps_altitude=18.2,
        gps_speed=0.4,
        gps_fix_timestamp_ms=int(now.timestamp() * 1000) - 2000,
        gps_samples=samples,
        server_time=now,
        client_platform="android",
    )
    assert blocked is False
    assert score == 0
    assert reasons == []
    assert msg is None



def test_blocks_cross_branch_ip_conflict_and_shared_ip():
    # 1. Exact configured IP belonging to another branch (Damietta -> الحفرة)
    blocked, score, reasons, msg, details = GeoAntiSpoofEngine.evaluate(
        user_lat=31.9565,
        user_lng=31.8133,
        gps_accuracy=14.2,
        is_mock_location=False,
        distance_to_branch=22.0,
        anchor_flags=_empty_anchors(),
        client_platform="android",
        client_ip="197.50.10.25",
        other_branch_ip_match="فرع الإدارة - دمياط الجديدة",
    )
    assert blocked is True
    assert score >= 95
    assert "IP_BELONGS_TO_OTHER_BRANCH" in reasons
    assert details["conflict_branch"] == "فرع الإدارة - دمياط الجديدة"
    assert msg and "شبكة فرع آخر" in msg

    # 2. Same-day shared IP used at another branch
    blocked2, score2, reasons2, msg2, _ = GeoAntiSpoofEngine.evaluate(
        user_lat=31.9565,
        user_lng=31.8133,
        gps_accuracy=14.2,
        is_mock_location=False,
        distance_to_branch=22.0,
        anchor_flags=_empty_anchors(),
        client_platform="web",
        client_ip="197.50.99.88",
        shared_ip_other_branch="مكتب كفر سعد",
    )
    assert blocked2 is True
    assert score2 >= 70
    assert "IP_SHARED_WITH_OTHER_BRANCH_TODAY" in reasons2
    assert msg2 and "نفس عنوان الـ IP" in msg2


def test_hmac_punch_request_signing():
    import hashlib
    import hmac
    from app.security.device_verifier import DeviceVerifier

    token = "super_secret_device_token_xyz"
    nonce = "nonce-123"
    punch_type = "CHECK_IN"
    lat, lng = 31.416734, 31.813621
    fp = "fp-device-abc"
    canonical = f"{nonce}|{punch_type}|{lat:.6f}|{lng:.6f}|{fp}"
    valid_sig = hmac.new(token.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()

    # Valid signature passes
    ok, err = DeviceVerifier.verify_punch_hmac_signature(
        token, valid_sig, nonce, punch_type, lat, lng, fp, require_signature=True
    )
    assert ok is True and err is None

    # Tampered coordinates fail HMAC check
    ok_bad, err_bad = DeviceVerifier.verify_punch_hmac_signature(
        token, valid_sig, nonce, punch_type, 31.999999, lng, fp, require_signature=True
    )
    assert ok_bad is False and "REQUEST_SIGNATURE_INVALID" in err_bad

    # Missing signature rejected when required
    ok_miss, err_miss = DeviceVerifier.verify_punch_hmac_signature(
        token, None, nonce, punch_type, lat, lng, fp, require_signature=True
    )
    assert ok_miss is False and "REQUEST_SIGNATURE_MISSING" in err_miss
