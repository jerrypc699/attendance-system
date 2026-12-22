import ipaddress
import json
import time
import urllib.request
from typing import Any, Dict, Optional, Tuple

from app.security.geo_verifier import haversine_distance_meters

# Simple in-memory TTL cache: {ip: (expires_at, geo_dict)}
_GEOIP_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_CACHE_TTL_SECONDS = 6 * 3600  # 6 hours


def is_public_routable_ip(client_ip: Optional[str]) -> bool:
    if not client_ip:
        return False
    clean = client_ip.strip()
    if clean.lower() in ("127.0.0.1", "::1", "localhost", "testclient"):
        return False
    try:
        ip_obj = ipaddress.ip_address(clean)
        return not (ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_reserved or ip_obj.is_multicast)
    except ValueError:
        return False


def lookup_ip_geo(client_ip: Optional[str], timeout_seconds: float = 2.0) -> Optional[Dict[str, Any]]:
    """
    Looks up approximate geolocation (city/governorate/ISP/mobile/proxy) for a public IP.
    Uses ip-api.com (free JSON endpoint) with a 6-hour in-memory cache and strict timeout
    so it never blocks or breaks attendance punches if the external API is slow/down.
    """
    if not is_public_routable_ip(client_ip):
        return None
    clean = client_ip.strip()  # type: ignore[union-attr]
    now = time.time()
    cached = _GEOIP_CACHE.get(clean)
    if cached and cached[0] > now:
        return cached[1]

    url = f"http://ip-api.com/json/{clean}?fields=status,country,regionName,city,lat,lon,isp,mobile,proxy"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "WalaaHR-Attendance/2.0"})
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("status") != "success":
            return None
        result = {
            "ip": clean,
            "country": data.get("country"),
            "region": data.get("regionName"),
            "city": data.get("city"),
            "lat": data.get("lat"),
            "lon": data.get("lon"),
            "isp": data.get("isp"),
            "mobile": bool(data.get("mobile", False)),
            "proxy": bool(data.get("proxy", False)),
        }
        _GEOIP_CACHE[clean] = (now + _CACHE_TTL_SECONDS, result)
        return result
    except Exception:
        return None


def verify_ip_geo_against_branch(
    client_ip: Optional[str],
    branch_lat: float,
    branch_lng: float,
    max_distance_km: float = 120.0,
    block_proxy_vpn: bool = True,
) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
    """
    Compares the GeoIP location of client_ip against the assigned branch coordinates.
    Important Egyptian ISP reality:
      - Mobile carrier data (Vodafone/Orange/Etisalat/WE mobile=True) often routes via Cairo.
        So we DO NOT hard-block mobile=True connections purely on GeoIP distance.
      - Fixed broadband / Wi-Fi (mobile=False, e.g. TE Data) is accurate at city/governorate level.
        If distance exceeds max_distance_km, we reject as GEOIP_LOCATION_MISMATCH.
      - VPN / Proxy (proxy=True) is rejected when block_proxy_vpn=True.

    Returns: (is_ok, rejection_reason, geo_info)
    """
    geo = lookup_ip_geo(client_ip)
    if not geo:
        # Fail-open if IP is private/local or lookup service unreachable
        return True, None, None

    if geo.get("lat") is None or geo.get("lon") is None:
        return True, None, geo

    dist_km = haversine_distance_meters(
        float(geo["lat"]), float(geo["lon"]), float(branch_lat), float(branch_lng)
    ) / 1000.0
    geo["distance_to_branch_km"] = round(dist_km, 1)

    # 1. Reject VPN / Proxy if enabled
    if block_proxy_vpn and geo.get("proxy"):
        return (
            False,
            f"VPN_OR_PROXY_DETECTED: تم رصد اتصال عبر VPN/Proxy ({geo.get('isp') or 'غير معروف'} - {geo.get('city') or '؟'}). يرجى إغلاقه والمحاولة مجدداً.",
            geo,
        )

    # 2. Skip hard distance block for mobile carrier IPs (4G/5G NAT often resolves to Cairo)
    if geo.get("mobile"):
        return True, None, geo

    # 3. Broadband/Wi-Fi IP mismatch beyond governorate threshold
    if dist_km > float(max_distance_km):
        city_label = geo.get("city") or geo.get("region") or "منطقة أخرى"
        region_label = geo.get("region") or ""
        loc_str = f"{city_label} ({region_label})" if region_label and region_label != city_label else city_label
        return (
            False,
            f"GEOIP_LOCATION_MISMATCH: موقع الـ IP الحقيقي ({loc_str} - {geo.get('isp') or ''}) يبعد حوالي {round(dist_km)} كم عن الفرع المخصص! تم رفض البصمة للاشتباه في تزييف الموقع.",
            geo,
        )

    return True, None, geo

