from typing import Any, Dict
from sqlalchemy.orm import Session
from app.config import settings
from app.models import SystemSetting

DEFAULT_RUNTIME_SETTINGS: Dict[str, Any] = {
    "FACE_SIMILARITY_THRESHOLD": settings.FACE_SIMILARITY_THRESHOLD,
    "LEGACY_VECTOR_SIMILARITY_THRESHOLD": settings.LEGACY_VECTOR_SIMILARITY_THRESHOLD,
    "PASSIVE_LIVENESS_THRESHOLD": settings.PASSIVE_LIVENESS_THRESHOLD,
    "CHALLENGE_EXPIRY_SECONDS": settings.CHALLENGE_EXPIRY_SECONDS,
    "DEFAULT_GEOFENCE_RADIUS_METERS": settings.DEFAULT_GEOFENCE_RADIUS_METERS,
    "MAX_GPS_ACCURACY_THRESHOLD_METERS": settings.MAX_GPS_ACCURACY_THRESHOLD_METERS,
    "REQUIRE_WIFI_OR_BEACON": settings.REQUIRE_WIFI_OR_BEACON,
    "REQUIRE_SERVER_FACE_AI": settings.REQUIRE_SERVER_FACE_AI,
    "PREVENT_DUPLICATE_PUNCH": settings.PREVENT_DUPLICATE_PUNCH,
    "QR_ROTATION_SECONDS": settings.QR_ROTATION_SECONDS,
    "TIMEZONE_OFFSET_HOURS": 2,
    "WORK_START_TIME": "09:00",
    "LATE_GRACE_MINUTES": 15,
    "PUNCH_AUTH_MODE": "FACE",  # 'FACE' | 'FINGERPRINT' | 'BOTH' | 'ANY'
    # Strict Anti-GPS-Spoofing Controls
    "STRICT_ANTI_SPOOF_ENABLED": True,
    "MIN_REAL_DISTANCE_METERS": 1.0,
    "IMPOSSIBLE_TRAVEL_MAX_KMH": 150.0,
    "MAX_SPOOF_RISK_SCORE": 60,
    "BLOCK_WEB_WITHOUT_QR_OR_IP": False,
    "BLOCK_ANDROID_PWA_PUNCH": True,
    "REQUIRE_LATEST_APP_VERSION": True,
    "MIN_APP_VERSION": "",
    "LATEST_ANDROID_DOWNLOAD_URL": "https://walaahr.dpdns.org/download-apk",
    "LATEST_IOS_DOWNLOAD_URL": "https://github.com/jerrypc699/attendance-system/releases/download/v2.0.32/WalaaHR-iOS-unsigned.ipa",
    "GEOIP_CHECK_ENABLED": True,
    "GEOIP_MAX_DISTANCE_KM": 120.0,
    "GEOIP_BLOCK_VPN_PROXY": True,
    "CELL_TOWER_CHECK_ENABLED": True,
    "CELL_TOWER_MAX_DISTANCE_KM": 15.0,
    "OPENCELLID_API_KEY": "",
    "REQUIRE_PUNCH_HMAC_SIGNATURE": False,
}


def get_runtime_settings(db: Session) -> Dict[str, Any]:
    merged = dict(DEFAULT_RUNTIME_SETTINGS)
    rows = db.query(SystemSetting).all()
    for row in rows:
        if row.key in merged:
            merged[row.key] = row.value
    return merged


def get_runtime_setting(db: Session, key: str) -> Any:
    row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
    if row is not None:
        return row.value
    return DEFAULT_RUNTIME_SETTINGS.get(key)


def update_runtime_settings(db: Session, updates: Dict[str, Any]) -> Dict[str, Any]:
    type_casters = {
        "FACE_SIMILARITY_THRESHOLD": float,
        "LEGACY_VECTOR_SIMILARITY_THRESHOLD": float,
        "PASSIVE_LIVENESS_THRESHOLD": float,
        "CHALLENGE_EXPIRY_SECONDS": int,
        "DEFAULT_GEOFENCE_RADIUS_METERS": int,
        "MAX_GPS_ACCURACY_THRESHOLD_METERS": float,
        "REQUIRE_WIFI_OR_BEACON": bool,
        "REQUIRE_SERVER_FACE_AI": bool,
        "PREVENT_DUPLICATE_PUNCH": bool,
        "QR_ROTATION_SECONDS": int,
        "TIMEZONE_OFFSET_HOURS": int,
        "WORK_START_TIME": str,
        "LATE_GRACE_MINUTES": int,
        "PUNCH_AUTH_MODE": lambda v: str(v).strip().upper() if str(v).strip().upper() in ("FACE", "FINGERPRINT", "BOTH", "ANY") else "FACE",
        "STRICT_ANTI_SPOOF_ENABLED": bool,
        "MIN_REAL_DISTANCE_METERS": float,
        "IMPOSSIBLE_TRAVEL_MAX_KMH": float,
        "MAX_SPOOF_RISK_SCORE": int,
        "BLOCK_WEB_WITHOUT_QR_OR_IP": bool,
        "BLOCK_ANDROID_PWA_PUNCH": bool,
        "REQUIRE_LATEST_APP_VERSION": bool,
        "MIN_APP_VERSION": str,
        "LATEST_ANDROID_DOWNLOAD_URL": str,
        "LATEST_IOS_DOWNLOAD_URL": str,
        "GEOIP_CHECK_ENABLED": bool,
        "GEOIP_MAX_DISTANCE_KM": float,
        "GEOIP_BLOCK_VPN_PROXY": bool,
        "CELL_TOWER_CHECK_ENABLED": bool,
        "CELL_TOWER_MAX_DISTANCE_KM": float,
        "OPENCELLID_API_KEY": str,
        "REQUIRE_PUNCH_HMAC_SIGNATURE": bool,
    }
    for key, raw_val in updates.items():
        if key not in type_casters:
            continue
        caster = type_casters[key]
        val = caster(raw_val)
        row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
        if row:
            row.value = val
        else:
            db.add(SystemSetting(key=key, value=val))
    db.commit()
    return get_runtime_settings(db)
