import json
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models import Branch, SystemSetting
from app.security.geo_verifier import haversine_distance_meters

BRANCH_CELL_TOWERS_KEY = "BRANCH_CELL_TOWERS"


def extract_cell_tower(
    cell_tower_payload: Optional[Dict[str, Any]],
    device_security_flags: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Extracts normalized cell tower info from either top-level payload or device_security_flags."""
    raw = cell_tower_payload
    if not raw and isinstance(device_security_flags, dict):
        raw = device_security_flags.get("cell_tower")
    if not isinstance(raw, dict):
        return None
    cell_key = str(raw.get("cell_key") or "").strip()
    if not cell_key:
        mcc = str(raw.get("mcc") or "").strip()
        mnc = str(raw.get("mnc") or "").strip()
        tac = str(raw.get("tac") or raw.get("lac") or "").strip()
        cid = str(raw.get("cid") or "").strip()
        if cid and cid != "0":
            cell_key = f"{mcc}:{mnc}:{tac}:{cid}"
    if not cell_key or cell_key.count(":") < 3:
        return None
    return {
        "cell_key": cell_key,
        "radio": raw.get("radio"),
        "mcc": raw.get("mcc"),
        "mnc": raw.get("mnc"),
        "tac": raw.get("tac") or raw.get("lac"),
        "cid": raw.get("cid"),
        "dbm": raw.get("dbm"),
    }


def _load_branch_cell_map(db: Session) -> Dict[str, List[str]]:
    row = db.query(SystemSetting).filter(SystemSetting.key == BRANCH_CELL_TOWERS_KEY).first()
    if not row or not isinstance(row.value, dict):
        return {}
    cleaned: Dict[str, List[str]] = {}
    for branch_code, keys in row.value.items():
        if isinstance(keys, list):
            cleaned[str(branch_code)] = [str(k).strip() for k in keys if str(k).strip()]
    return cleaned


def _save_branch_cell_map(db: Session, mapping: Dict[str, List[str]]) -> None:
    row = db.query(SystemSetting).filter(SystemSetting.key == BRANCH_CELL_TOWERS_KEY).first()
    if row:
        row.value = mapping
    else:
        db.add(SystemSetting(key=BRANCH_CELL_TOWERS_KEY, value=mapping))


def _lookup_opencellid(
    cell: Dict[str, Any], api_key: str, timeout_seconds: float = 2.0
) -> Optional[Tuple[float, float]]:
    """Optional external cell-tower lookup using OpenCelliD API if OPENCELLID_API_KEY is configured."""
    if not api_key:
        return None
    mcc, mnc, tac, cid = cell.get("mcc"), cell.get("mnc"), cell.get("tac"), cell.get("cid")
    if not (mcc and mnc and tac and cid):
        return None
    url = (
        f"https://opencellid.org/cell/get?key={api_key}"
        f"&mcc={mcc}&mnc={mnc}&lac={tac}&cellid={cid}&format=json"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "WalaaHR-Attendance/2.0"})
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if "lat" in data and "lon" in data:
            return float(data["lat"]), float(data["lon"])
    except Exception:
        pass
    return None


def verify_cell_tower_against_branch(
    db: Session,
    cell: Optional[Dict[str, Any]],
    target_branch: Branch,
    max_distance_km: float = 15.0,
    opencellid_api_key: str = "",
) -> Tuple[bool, Optional[str], Dict[str, Any]]:
    """
    Verifies a serving Cell Tower against:
      1. Cross-branch learned Cell Tower map (free, instant, zero API key needed).
         If a tower recorded at Branch A is used while claiming GPS at Branch B -> REJECT!
      2. Optional OpenCelliD coordinate lookup (if OPENCELLID_API_KEY is set).
    """
    if not cell:
        return True, None, {}

    cell_key = cell["cell_key"]
    details: Dict[str, Any] = {"cell_key": cell_key, "radio": cell.get("radio"), "dbm": cell.get("dbm")}

    # 1. Cross-branch learned cell tower check
    cell_map = _load_branch_cell_map(db)
    target_code = str(target_branch.code)
    for other_code, keys in cell_map.items():
        if other_code != target_code and cell_key in keys:
            # Ensure the other branch is actually far from target_branch (> 5 km)
            other_branch = db.query(Branch).filter(Branch.code == other_code).first()
            if other_branch:
                branch_gap_km = haversine_distance_meters(
                    target_branch.latitude,
                    target_branch.longitude,
                    other_branch.latitude,
                    other_branch.longitude,
                ) / 1000.0
                if branch_gap_km > 5.0:
                    details["conflict_branch_code"] = other_code
                    details["conflict_branch_name"] = other_branch.name
                    details["branch_gap_km"] = round(branch_gap_km, 1)
                    return (
                        False,
                        f"CELL_TOWER_BRANCH_CONFLICT: تم رفض البصمة لأن برج الاتصالات المتصل به الهاتف ({cell_key}) يخص فرعاً آخر ({other_branch.name} — يبعد {round(branch_gap_km)} كم)!",
                        details,
                    )

    # 2. Optional OpenCelliD coordinate check
    if opencellid_api_key:
        coords = _lookup_opencellid(cell, opencellid_api_key.strip())
        if coords:
            tower_dist_km = haversine_distance_meters(
                coords[0], coords[1], target_branch.latitude, target_branch.longitude
            ) / 1000.0
            details["tower_lat"] = coords[0]
            details["tower_lon"] = coords[1]
            details["tower_distance_km"] = round(tower_dist_km, 1)
            if tower_dist_km > float(max_distance_km):
                return (
                    False,
                    f"CELL_TOWER_OUT_OF_RANGE: برج الاتصالات الحقيقي يبعد {round(tower_dist_km, 1)} كم عن الفرع المخصص! تم رفض البصمة للاشتباه في تزييف الموقع.",
                    details,
                )

    return True, None, details


def learn_branch_cell_tower(db: Session, cell: Optional[Dict[str, Any]], branch: Optional[Branch]) -> None:
    """
    Learns a verified serving Cell Tower for a branch after an APPROVED, non-spoofed punch.
    Keeps up to 30 most recent towers per branch.
    """
    if not cell or not branch:
        return
    cell_key = cell["cell_key"]
    code = str(branch.code)
    cell_map = _load_branch_cell_map(db)
    # Never overwrite a tower already owned by another branch
    for other_code, keys in cell_map.items():
        if other_code != code and cell_key in keys:
            return
    existing = cell_map.get(code, [])
    if cell_key not in existing:
        existing.append(cell_key)
        cell_map[code] = existing[-30:]
        _save_branch_cell_map(db, cell_map)

