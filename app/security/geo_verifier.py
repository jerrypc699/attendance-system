import ipaddress
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from app.config import settings
from app.security.qr_verifier import RotatingQRVerifier


def haversine_distance_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate great-circle distance between two WGS84 points in meters."""
    R = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return R * c


def _ip_matches_allowed(client_ip: Optional[str], allowed_ips: Optional[List[str]]) -> bool:
    if not client_ip or not allowed_ips:
        return False
    try:
        ip_obj = ipaddress.ip_address(client_ip.strip())
    except ValueError:
        return False

    for entry in allowed_ips:
        clean = entry.strip()
        if not clean:
            continue
        try:
            if "/" in clean:
                if ip_obj in ipaddress.ip_network(clean, strict=False):
                    return True
            else:
                if ip_obj == ipaddress.ip_address(clean):
                    return True
        except ValueError:
            continue
    return False


class GeoAntiSpoofEngine:
    """
    Server-Side Anti-GPS-Spoofing Risk Engine.
    Catches Fake GPS apps, emulator/rooted devices, frozen coordinates, exact branch-center
    spoofing (0m trap), impossible travel (teleportation), and anomalous GPS telemetry
    across Android, iOS, and Web clients.
    """

    ROUND_SUSPICIOUS_ACCURACIES = {0.0, 1.0, 5.0, 10.0, 15.0}

    @staticmethod
    def evaluate(
        user_lat: float,
        user_lng: float,
        gps_accuracy: float,
        is_mock_location: bool,
        distance_to_branch: Optional[float],
        anchor_flags: Dict[str, bool],
        client_platform: str = "unknown",
        gps_altitude: Optional[float] = None,
        gps_speed: Optional[float] = None,
        gps_fix_timestamp_ms: Optional[int] = None,
        gps_samples: Optional[List[Dict[str, Any]]] = None,
        device_security_flags: Optional[Dict[str, Any]] = None,
        recent_logs: Optional[List[Any]] = None,
        client_ip: Optional[str] = None,
        other_branch_ip_match: Optional[str] = None,
        shared_ip_other_branch: Optional[str] = None,
        server_time: Optional[datetime] = None,
        min_real_distance_meters: float = 1.0,
        impossible_travel_max_kmh: float = 150.0,
        max_risk_score: int = 60,
        block_web_without_anchor: bool = False,
    ) -> Tuple[bool, int, List[str], Optional[str], Dict[str, Any]]:
        """
        Returns: (is_spoofed_block, risk_score, risk_reasons, rejection_message, details)
        """
        score = 0
        reasons: List[str] = []
        details: Dict[str, Any] = {
            "client_platform": (client_platform or "unknown").lower(),
            "gps_samples_count": len(gps_samples) if gps_samples else 0,
        }
        has_strong_physical_anchor = bool(
            anchor_flags.get("qr_matched")
            or anchor_flags.get("wifi_matched")
            or anchor_flags.get("beacon_matched")
            or anchor_flags.get("office_ip_matched")
        )
        sec_flags = device_security_flags if isinstance(device_security_flags, dict) else {}
        now_utc = server_time or datetime.now(timezone.utc)
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)

        # 1. OS-level Mock Location flag (instant critical block)
        if is_mock_location:
            score += 100
            reasons.append("MOCK_PROVIDER_FLAG")

        # 2. Client security/tamper flags (Android/iOS/Web)
        if sec_flags.get("mock_location_app_detected"):
            score += 90
            reasons.append("MOCK_APP_INSTALLED_OR_ACTIVE")
        if sec_flags.get("is_rooted_or_jailbroken"):
            score += 75
            reasons.append("ROOT_OR_JAILBREAK_DETECTED")
        if sec_flags.get("is_emulator"):
            score += 85
            reasons.append("EMULATOR_DETECTED")
        if sec_flags.get("developer_options_enabled"):
            score += 35
            reasons.append("DEVELOPER_OPTIONS_ENABLED")
        if sec_flags.get("webdriver_detected"):
            score += 80
            reasons.append("BROWSER_AUTOMATION_DETECTED")

        # 3. Exact / near-zero distance to branch center trap (0m Fake GPS fingerprint)
        if distance_to_branch is not None:
            min_dist = max(0.0, float(min_real_distance_meters))
            if distance_to_branch <= min_dist and not has_strong_physical_anchor:
                score += 70
                reasons.append(f"EXACT_BRANCH_CENTER_{round(distance_to_branch, 2)}M")
                details["exact_center_hit"] = True
            elif distance_to_branch <= max(min_dist, 2.0) and not has_strong_physical_anchor:
                score += 35
                reasons.append(f"NEAR_ZERO_DISTANCE_{round(distance_to_branch, 2)}M")

        # 4. Zero / impossible accuracy
        if gps_accuracy is not None and gps_accuracy <= 0.0:
            score += 70
            reasons.append("IMPOSSIBLE_ZERO_ACCURACY")
        elif gps_accuracy is not None and gps_accuracy in GeoAntiSpoofEngine.ROUND_SUSPICIOUS_ACCURACIES:
            alt_is_zero = gps_altitude is not None and abs(float(gps_altitude)) < 0.001
            spd_is_zero = gps_speed is None or abs(float(gps_speed)) < 0.001
            if alt_is_zero and spd_is_zero and not has_strong_physical_anchor:
                score += 40
                reasons.append("SUSPICIOUS_ROUND_ACCURACY_ZERO_ALT")

        # 5. Stale GPS fix timestamp check
        if gps_fix_timestamp_ms is not None and gps_fix_timestamp_ms > 0:
            fix_age_sec = (now_utc.timestamp() * 1000.0 - float(gps_fix_timestamp_ms)) / 1000.0
            details["gps_fix_age_seconds"] = round(fix_age_sec, 1)
            if fix_age_sec > 60.0 or fix_age_sec < -30.0:
                score += 45
                reasons.append(f"STALE_OR_FUTURE_GPS_FIX_{round(fix_age_sec, 1)}S")

        # 6. Frozen GPS multi-sample stream check (identical coordinates across sequential reads)
        if isinstance(gps_samples, list) and len(gps_samples) >= 2:
            valid_samples = [
                s for s in gps_samples
                if isinstance(s, dict) and s.get("latitude") is not None and s.get("longitude") is not None
            ]
            if len(valid_samples) >= 2:
                first = valid_samples[0]
                all_identical = all(
                    abs(float(s["latitude"]) - float(first["latitude"])) < 1e-7
                    and abs(float(s["longitude"]) - float(first["longitude"])) < 1e-7
                    and (
                        s.get("accuracy") is None
                        or first.get("accuracy") is None
                        or abs(float(s["accuracy"]) - float(first["accuracy"])) < 1e-4
                    )
                    for s in valid_samples[1:]
                )
                if all_identical and not has_strong_physical_anchor:
                    score += 25
                    reasons.append("FROZEN_GPS_STREAM")
                    details["frozen_stream"] = True

                # Check jump between sequential samples (instant teleport inside single punch)
                last = valid_samples[-1]
                sample_jump_m = haversine_distance_meters(
                    float(first["latitude"]),
                    float(first["longitude"]),
                    float(last["latitude"]),
                    float(last["longitude"]),
                )
                if sample_jump_m > 250.0:
                    score += 75
                    reasons.append(f"INTRA_PUNCH_JUMP_{round(sample_jump_m, 1)}M")

        # 7. Historical checks against recent punches by the same employee
        if recent_logs:
            # 7a. Impossible Travel (Teleportation: e.g., Damietta -> الحفرة in minutes)
            max_kmh = max(60.0, float(impossible_travel_max_kmh))
            for prev in recent_logs:
                prev_lat = getattr(prev, "latitude", None)
                prev_lng = getattr(prev, "longitude", None)
                prev_ts = getattr(prev, "server_timestamp", None)
                if prev_lat is None or prev_lng is None or prev_ts is None:
                    continue
                if abs(prev_lat) < 0.0001 and abs(prev_lng) < 0.0001:
                    continue
                if prev_ts.tzinfo is None:
                    prev_ts = prev_ts.replace(tzinfo=timezone.utc)
                elapsed_hours = (now_utc - prev_ts).total_seconds() / 3600.0
                if elapsed_hours <= 0 or elapsed_hours > 24.0:
                    continue
                dist_km = haversine_distance_meters(prev_lat, prev_lng, user_lat, user_lng) / 1000.0
                # Ignore very short GPS drift (< 5 km)
                if dist_km >= 5.0:
                    effective_hours = max(elapsed_hours, 1.0 / 60.0)  # floor at 1 min
                    speed_kmh = dist_km / effective_hours
                    if speed_kmh > max_kmh:
                        score += 85
                        reasons.append(f"IMPOSSIBLE_TRAVEL_{round(dist_km, 1)}KM_{round(speed_kmh, 0)}KMH")
                        details["impossible_travel_km"] = round(dist_km, 2)
                        details["impossible_travel_kmh"] = round(speed_kmh, 1)
                        break

            # 7b. Repeated exact identical coordinates across previous punches
            identical_prev_count = 0
            for prev in recent_logs[:5]:
                prev_lat = getattr(prev, "latitude", None)
                prev_lng = getattr(prev, "longitude", None)
                if prev_lat is None or prev_lng is None:
                    continue
                if abs(prev_lat - user_lat) < 1e-6 and abs(prev_lng - user_lng) < 1e-6:
                    identical_prev_count += 1
            if identical_prev_count >= 1 and not has_strong_physical_anchor:
                score += 30 if identical_prev_count >= 2 else 20
                reasons.append(f"REPEATED_IDENTICAL_COORDS_{identical_prev_count}")
                details["identical_prev_count"] = identical_prev_count

        # 7.5 Cross-Branch IP Conflict Trap (catches Damietta IP signing in at الحفرة!)
        if other_branch_ip_match:
            score += 95
            reasons.append(f"IP_BELONGS_TO_OTHER_BRANCH")
            details["conflict_branch"] = other_branch_ip_match
            details["conflict_ip"] = client_ip
        elif shared_ip_other_branch and not has_strong_physical_anchor:
            score += 70
            reasons.append("IP_SHARED_WITH_OTHER_BRANCH_TODAY")
            details["conflict_branch"] = shared_ip_other_branch
            details["conflict_ip"] = client_ip

        # 8. Web browser strictness policy (when enabled by admin)
        platform_clean = (client_platform or "unknown").strip().lower()
        if block_web_without_anchor and platform_clean == "web" and not has_strong_physical_anchor:
            score = max(score, int(max_risk_score) + 1)
            reasons.append("WEB_REQUIRES_QR_OR_OFFICE_IP")

        details["risk_score"] = score
        details["risk_reasons"] = reasons

        is_blocked = score >= int(max_risk_score)
        if not is_blocked:
            return False, score, reasons, None, details

        # Build clear Arabic rejection message
        if is_mock_location:
            msg = "MOCK_GPS_DETECTED: تم رصد تطبيق موقع وهمي (Fake GPS) على الهاتف!"
        elif "IP_BELONGS_TO_OTHER_BRANCH" in reasons:
            cb = details.get("conflict_branch", "فرع آخر")
            msg = f"GPS_SPOOF_DETECTED: تم رفض التوقيع لأن عنوان الـ IP يطابق شبكة فرع آخر ({cb})! تم تسجيل محاولة تلاعب بالموقع."
        elif "IP_SHARED_WITH_OTHER_BRANCH_TODAY" in reasons:
            cb = details.get("conflict_branch", "فرع آخر")
            msg = f"GPS_SPOOF_DETECTED: تم رفض التوقيع لأن نفس عنوان الـ IP استُخدم اليوم في فرع آخر ({cb})! يرجى مسح كود QR أو إغلاق برامج تغيير الموقع."
        elif "WEB_REQUIRES_QR_OR_OFFICE_IP" in reasons:
            msg = "WEB_ANCHOR_REQUIRED: تم منع التوقيع عبر الويب بدون مسح كود QR المتغير أو الاتصال بشبكة الشركة. يرجى استخدام التطبيق الرسمي أو مسح QR المدخل."
        elif "IMPOSSIBLE_TRAVEL" in " ".join(reasons):
            km = details.get("impossible_travel_km", "?")
            msg = f"GPS_SPOOF_DETECTED: تم رصد انتقال جغرافي مستحيل ({km} كم في وقت قصير)! تم رفض التوقيع وتسجيل مخالفة أمنية."
        elif any(r.startswith("EXACT_BRANCH_CENTER") for r in reasons):
            msg = "GPS_SPOOF_DETECTED: إحداثيات الموقع مطابقة بشكل غير طبيعي لمركز الفرع (0م — بصمة Fake GPS). يرجى إغلاق برامج تزييف الموقع أو مسح كود QR المدخل."
        elif "FROZEN_GPS_STREAM" in reasons or any(r.startswith("REPEATED_IDENTICAL_COORDS") for r in reasons):
            msg = "GPS_SPOOF_DETECTED: تم رصد إحداثيات GPS ثابتة/مجمّدة وغير طبيعية (بصمة Fake GPS). يرجى إغلاق برامج تغيير الموقع والمحاولة من الموقع الفعلي."
        else:
            msg = f"GPS_SPOOF_DETECTED: تم رفض التوقيع للاشتباه في تلاعب بالموقع الجغرافي (درجة المخاطرة {score}/100: {', '.join(reasons[:3])})."

        return True, score, reasons, msg, details


class GeoVerifier:
    @staticmethod
    def verify_location(
        user_lat: float,
        user_lng: float,
        gps_accuracy: float,
        is_mock_location: bool,
        branch_lat: float,
        branch_lng: float,
        geofence_radius: int,
        client_wifi_bssid: Optional[str] = None,
        branch_allowed_bssids: Optional[List[str]] = None,
        client_beacon_uuid: Optional[str] = None,
        branch_allowed_beacons: Optional[List[str]] = None,
        client_ip: Optional[str] = None,
        branch_allowed_public_ips: Optional[List[str]] = None,
        qr_token: Optional[str] = None,
        branch_code: Optional[str] = None,
        branch_qr_secret: Optional[str] = None,
        branch_require_qr: bool = False,
        max_gps_accuracy: Optional[float] = None,
        require_physical_anchor: Optional[bool] = None,
        qr_rotation_seconds: Optional[int] = None,
    ) -> Tuple[bool, Optional[str], float, dict]:
        """
        Multi-factor physical presence validation (works on Android Native, iOS Native & Web PWA):
          1. Anti-Mock GPS check
          2. Valid coordinates & GPS accuracy threshold
          3. Haversine Geofence distance
          4. Physical Anchors: Office Wi-Fi BSSID / BLE Beacon / Office Public IP / Rotating Entrance QR
        Returns: (is_valid, failure_reason, distance_meters, anchor_flags)
        """
        flags = {
            "wifi_matched": False,
            "beacon_matched": False,
            "office_ip_matched": False,
            "qr_matched": False,
        }

        # 1. Anti-Mock / Fake GPS check
        if is_mock_location:
            return (
                False,
                "MOCK_GPS_DETECTED: تم رصد تطبيق موقع وهمي (Fake GPS) على الهاتف!",
                0.0,
                flags,
            )

        # 2. Reject null-island / missing GPS coordinates
        if abs(user_lat) < 0.0001 and abs(user_lng) < 0.0001:
            return (
                False,
                "GPS_UNAVAILABLE: لم يتم التقاط إحداثيات GPS حقيقية. يرجى تفعيل الموقع (Location) والمحاولة مجدداً.",
                0.0,
                flags,
            )

        # 3. GPS Accuracy threshold
        acc_limit = max_gps_accuracy if max_gps_accuracy is not None else settings.MAX_GPS_ACCURACY_THRESHOLD_METERS
        if gps_accuracy > acc_limit:
            return (
                False,
                f"LOW_GPS_ACCURACY: دقة إشارة الموقع ضعيفة ({round(gps_accuracy, 1)}م، الحد الأقصى {acc_limit}م). اقترب من النافذة أو فعّل الدقة العالية.",
                0.0,
                flags,
            )

        # 4. Geofence distance
        distance = haversine_distance_meters(user_lat, user_lng, branch_lat, branch_lng)
        effective_allowed_distance = geofence_radius + 10.0

        # 5. Evaluate all physical anchors
        branch_allowed_bssids = branch_allowed_bssids or []
        if client_wifi_bssid and branch_allowed_bssids:
            clean_bssid = client_wifi_bssid.strip().lower()
            flags["wifi_matched"] = any(clean_bssid == a.strip().lower() for a in branch_allowed_bssids)

        branch_allowed_beacons = branch_allowed_beacons or []
        if client_beacon_uuid and branch_allowed_beacons:
            clean_beacon = client_beacon_uuid.strip().lower()
            flags["beacon_matched"] = any(clean_beacon == a.strip().lower() for a in branch_allowed_beacons)

        branch_allowed_public_ips = branch_allowed_public_ips or []
        flags["office_ip_matched"] = _ip_matches_allowed(client_ip, branch_allowed_public_ips)

        if qr_token and branch_code and branch_qr_secret:
            qr_ok, _ = RotatingQRVerifier.verify_token(
                token=qr_token,
                branch_code=branch_code,
                qr_secret=branch_qr_secret,
                rotation_seconds=qr_rotation_seconds,
            )
            flags["qr_matched"] = qr_ok

        # 6. Strict geofence check
        if distance > effective_allowed_distance:
            return (
                False,
                f"GEOFENCE_EXCEEDED: أنت خارج نطاق مقر الشركة (المسافة {round(distance, 1)}م، المسموح {geofence_radius}م).",
                round(distance, 2),
                flags,
            )

        # 7. Branch mandatory rotating entrance QR
        if branch_require_qr and not flags["qr_matched"]:
            return (
                False,
                "QR_REQUIRED: يجب مسح كود الـ QR المتغير المعروض على شاشة مدخل الشركة لتأكيد تواجدك.",
                round(distance, 2),
                flags,
            )

        # 8. Defense-in-depth physical anchors (Office IP / QR / Wi-Fi BSSID / BLE Beacon)
        enforce_anchor = require_physical_anchor if require_physical_anchor is not None else settings.REQUIRE_WIFI_OR_BEACON
        has_anchors_configured = bool(branch_allowed_bssids or branch_allowed_beacons or branch_allowed_public_ips)
        if has_anchors_configured and enforce_anchor:
            if not any(flags.values()):
                return (
                    False,
                    "PHYSICAL_ANCHOR_MISMATCH: أنت داخل النطاق الجغرافي ولكنك غير متصل بشبكة Wi-Fi الشركة ولم تقم بمسح كود QR المدخل.",
                    round(distance, 2),
                    flags,
                )

        return True, None, round(distance, 2), flags
