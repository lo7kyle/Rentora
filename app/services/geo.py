"""Geospatial walkability, park proximity, and Micron North San Jose commute checks.

Uses free OpenStreetMap APIs:
1. Nominatim (`nominatim.openstreetmap.org`) to geocode South Bay addresses.
2. Overpass API (`overpass-api.de`) to discover parks and dog parks within
   1.5 miles (walking distance) or 2.5 miles (<5 minute drive).

Includes in-memory caching and graceful heuristic fallback when offline or
rate-limited so ingestion never fails on third-party geo timeouts.
"""

import logging
import math
import re
from typing import Dict, Optional, Tuple

import httpx

from app.config import Settings, get_settings
from app.schemas import ParsedRentalListing, WalkabilityAssessment
from app.services.ssl_utils import build_ssl_context

logger = logging.getLogger(__name__)

# Simple process-level cache keyed by normalized query string to respect OSM rate limits.
_GEO_CACHE: Dict[str, WalkabilityAssessment] = {}

SAFETY_RED_FLAG_TERMS = (
    "high crime",
    "unsafe",
    "sketchy",
    "busy highway",
    "freeway noise",
    "no sidewalk",
    "industrial corridor",
)
WALKABLE_POSITIVE_TERMS = (
    "walkable",
    "sidewalk",
    "quiet neighborhood",
    "cul-de-sac",
    "cul de sac",
    "safe neighborhood",
    "park nearby",
    "walking trail",
    "creek trail",
    "dog park",
    "greenbelt",
)


# Known South Bay fallback coordinates so city/ZIP lookups work instantly even offline
_SOUTH_BAY_COORDS: Dict[str, Tuple[float, float, str, str]] = {
    "san jose": (37.3382, -121.8863, "San Jose", "CA"),
    "north san jose": (37.3861, -121.9235, "San Jose", "CA"),
    "santa clara": (37.3541, -121.9552, "Santa Clara", "CA"),
    "sunnyvale": (37.3688, -122.0363, "Sunnyvale", "CA"),
    "milpitas": (37.4323, -121.8996, "Milpitas", "CA"),
    "mountain view": (37.3861, -122.0839, "Mountain View", "CA"),
    "campbell": (37.2872, -121.9500, "Campbell", "CA"),
    "cupertino": (37.3230, -122.0322, "Cupertino", "CA"),
    "los gatos": (37.2358, -121.9624, "Los Gatos", "CA"),
    "saratoga": (37.2638, -122.0230, "Saratoga", "CA"),
    "palo alto": (37.4419, -122.1430, "Palo Alto", "CA"),
    "fremont": (37.5485, -121.9886, "Fremont", "CA"),
    "95131": (37.3861, -121.8995, "San Jose", "CA"),
    "95132": (37.4055, -121.8630, "San Jose", "CA"),
    "95133": (37.3670, -121.8660, "San Jose", "CA"),
    "95134": (37.4050, -121.9460, "San Jose", "CA"),
    "95135": (37.3110, -121.7560, "San Jose", "CA"),
    "95136": (37.2740, -121.8560, "San Jose", "CA"),
    "95138": (37.2600, -121.7750, "San Jose", "CA"),
    "95123": (37.2460, -121.8320, "San Jose", "CA"),
    "95124": (37.2590, -121.9220, "San Jose", "CA"),
    "95125": (37.2990, -121.8950, "San Jose", "CA"),
    "95126": (37.3260, -121.9150, "San Jose", "CA"),
    "95128": (37.3170, -121.9440, "San Jose", "CA"),
    "95129": (37.3110, -121.9950, "San Jose", "CA"),
    "95110": (37.3450, -121.9080, "San Jose", "CA"),
    "95112": (37.3450, -121.8830, "San Jose", "CA"),
    "95117": (37.3130, -121.9640, "San Jose", "CA"),
    "95050": (37.3510, -121.9550, "Santa Clara", "CA"),
    "95051": (37.3490, -121.9820, "Santa Clara", "CA"),
    "95054": (37.3920, -121.9620, "Santa Clara", "CA"),
    "94085": (37.3880, -122.0180, "Sunnyvale", "CA"),
    "94086": (37.3720, -122.0250, "Sunnyvale", "CA"),
    "94087": (37.3530, -122.0380, "Sunnyvale", "CA"),
    "94089": (37.4120, -122.0080, "Sunnyvale", "CA"),
    "95035": (37.4323, -121.8996, "Milpitas", "CA"),
    "95014": (37.3230, -122.0322, "Cupertino", "CA"),
    "95008": (37.2872, -121.9500, "Campbell", "CA"),
    "94040": (37.3790, -122.0870, "Mountain View", "CA"),
    "94041": (37.3890, -122.0780, "Mountain View", "CA"),
    "94043": (37.4060, -122.0750, "Mountain View", "CA"),
}


def fallback_city_coords(city: Optional[str], zip_code: Optional[str] = None) -> Optional[Tuple[float, float]]:
    """Return approximate `(lat, lon)` for a South Bay city or ZIP when exact geocode is absent."""
    if zip_code and zip_code.strip() in _SOUTH_BAY_COORDS:
        lat, lon, _, _ = _SOUTH_BAY_COORDS[zip_code.strip()]
        return lat, lon
    if city:
        key = city.strip().lower().split(",")[0].strip()
        if key in _SOUTH_BAY_COORDS:
            lat, lon, _, _ = _SOUTH_BAY_COORDS[key]
            return lat, lon
    return None


async def geocode_location(
    query: str,
    settings: Optional[Settings] = None,
) -> dict:
    """Resolve a user-entered city, neighborhood, or ZIP into `{lat, lon, city, state, zip_code, label}`."""
    cfg = settings or get_settings()
    cleaned = (query or "").strip()
    key = cleaned.lower().split(",")[0].strip()

    if key in _SOUTH_BAY_COORDS:
        lat, lon, city, state = _SOUTH_BAY_COORDS[key]
        zip_code = key if re.fullmatch(r"\d{5}", key) else None
        return {
            "lat": lat,
            "lon": lon,
            "city": city,
            "state": state,
            "zip_code": zip_code,
            "label": cleaned or f"{city}, {state}",
        }

    if cfg.enable_geo_lookup and cleaned:
        headers = {"User-Agent": "Rentora-SouthBay-RentalPipeline/1.0 (local-research-app)"}
        try:
            async with httpx.AsyncClient(
                timeout=cfg.geo_timeout_seconds,
                headers=headers,
                verify=build_ssl_context(),
            ) as client:
                resp = await client.get(
                    "https://nominatim.openstreetmap.org/search",
                    params={
                        "q": cleaned if "us" in cleaned.lower() else f"{cleaned}, USA",
                        "format": "json",
                        "addressdetails": 1,
                        "limit": 1,
                        "countrycodes": "us",
                    },
                )
                resp.raise_for_status()
                items = resp.json()
                if items:
                    first = items[0]
                    addr = first.get("address") or {}
                    city = (
                        addr.get("city")
                        or addr.get("town")
                        or addr.get("village")
                        or addr.get("suburb")
                        or cleaned.split(",")[0].strip()
                    )
                    state = addr.get("state") or "CA"
                    if len(state) > 2 and state.lower() == "california":
                        state = "CA"
                    zip_code = addr.get("postcode")
                    if zip_code:
                        zip_code = zip_code.split("-")[0][:5]
                    return {
                        "lat": float(first["lat"]),
                        "lon": float(first["lon"]),
                        "city": city,
                        "state": state[:2].upper() if len(state) == 2 else "CA",
                        "zip_code": zip_code,
                        "label": f"{city}, {state[:2].upper() if len(state) == 2 else 'CA'}",
                    }
        except Exception as exc:
            logger.info("Nominatim geocode_location fallback for %r: %s", cleaned, exc)

    return {
        "lat": cfg.micron_lat,
        "lon": cfg.micron_lon,
        "city": cleaned.split(",")[0].strip() or "San Jose",
        "state": "CA",
        "zip_code": cleaned if re.fullmatch(r"\d{5}", cleaned) else None,
        "label": cleaned or "San Jose, CA",
    }


async def reverse_geocode_coords(
    lat: float,
    lon: float,
    settings: Optional[Settings] = None,
) -> dict:
    """Resolve map coordinates `(lat, lon)` into `{lat, lon, city, state, zip_code, label}`."""
    cfg = settings or get_settings()
    if cfg.enable_geo_lookup:
        headers = {"User-Agent": "Rentora-SouthBay-RentalPipeline/1.0 (local-research-app)"}
        try:
            async with httpx.AsyncClient(
                timeout=cfg.geo_timeout_seconds,
                headers=headers,
                verify=build_ssl_context(),
            ) as client:
                resp = await client.get(
                    "https://nominatim.openstreetmap.org/reverse",
                    params={"lat": lat, "lon": lon, "format": "json", "addressdetails": 1},
                )
                resp.raise_for_status()
                data = resp.json()
                addr = data.get("address") or {}
                city = (
                    addr.get("city")
                    or addr.get("town")
                    or addr.get("village")
                    or addr.get("suburb")
                    or "San Jose"
                )
                state = addr.get("state") or "CA"
                if state.lower() == "california":
                    state = "CA"
                zip_code = addr.get("postcode")
                if zip_code:
                    zip_code = zip_code.split("-")[0][:5]
                st_code = state[:2].upper() if len(state) == 2 else "CA"
                return {
                    "lat": lat,
                    "lon": lon,
                    "city": city,
                    "state": st_code,
                    "zip_code": zip_code,
                    "label": f"{city}, {st_code}",
                }
        except Exception as exc:
            logger.info("Reverse geocode fallback for (%s, %s): %s", lat, lon, exc)

    # Nearest known South Bay city fallback
    nearest_city = "San Jose"
    best_dist = 1e9
    for _, (clat, clon, cname, _) in _SOUTH_BAY_COORDS.items():
        d = haversine_miles(lat, lon, clat, clon)
        if d < best_dist:
            best_dist = d
            nearest_city = cname
    return {
        "lat": lat,
        "lon": lon,
        "city": nearest_city,
        "state": "CA",
        "zip_code": None,
        "label": f"{nearest_city}, CA",
    }


# Geofenced South Bay avoided zone anchors (universities, airport flight path, mall traffic)
_SCU_COORDS = (37.3496, -121.9390)
_SJSU_COORDS = (37.3352, -121.8811)
_SJC_AIRPORT_COORDS = (37.3639, -121.9289)
_VALLEY_FAIR_COORDS = (37.3253, -121.9462)

# Major South Bay freeway interchanges (US-101, I-880, I-280, CA-237, CA-87, CA-85, I-680)
_SOUTH_BAY_FREEWAY_POINTS = (
    (37.4050, -121.9450),  # CA-237 & N First St
    (37.4170, -121.9150),  # CA-237 & I-880
    (37.4000, -121.9800),  # CA-237 & Lawrence / Great America
    (37.4030, -122.0280),  # US-101 & Mathilda / CA-237
    (37.4120, -122.0750),  # US-101 & Shoreline
    (37.3860, -121.9550),  # US-101 & Bowers / Great America
    (37.3760, -121.9220),  # US-101 & Trimble / De La Cruz
    (37.3680, -121.9080),  # US-101 & I-880
    (37.3540, -121.8740),  # US-101 & McKee / Julian
    (37.3320, -121.8550),  # US-101 & I-280 / I-680
    (37.2950, -121.8250),  # US-101 & Capitol Expwy
    (37.2530, -121.7970),  # US-101 & CA-85
    (37.3870, -121.8940),  # I-880 & Montague / Brokaw
    (37.4340, -121.9120),  # I-880 & Calaveras
    (37.4200, -121.8800),  # I-680 & Calaveras
    (37.3900, -121.8620),  # I-680 & Berryessa / Hostetter
    (37.3260, -121.9440),  # I-280 & I-880 / Stevens Creek
    (37.3230, -121.9950),  # I-280 & Lawrence / Saratoga
    (37.3290, -122.0320),  # I-280 & Wolfe / De Anza
    (37.3380, -122.0650),  # I-280 & CA-85
    (37.2950, -121.9320),  # CA-17 & Hamilton / Campbell
    (37.2720, -121.9500),  # CA-17 & CA-85
    (37.2520, -121.8630),  # CA-85 & CA-87
    (37.3100, -121.8830),  # CA-87 & Curtner / Alma
    (37.3500, -121.9050),  # CA-87 & Taylor / Skyport
)

# ZIP & city sets for Kyle & Cindy's preferred vs. non-preferred South Bay areas
_NORTH_SJ_ZIPS = {"95134", "95131", "95132", "95054"}
_SOUTH_SJ_ZIPS = {"95119", "95120", "95123", "95136", "95138", "95139"}
_EAST_SJ_ZIPS = {"95116", "95121", "95122", "95127", "95148"}
_PREFERRED_CITIES = {
    "north san jose": "North San Jose / Rivermark",
    "santa clara": "Santa Clara",
}

# Major South Bay arterial/expressway street names for main-road detection
_MAIN_ROAD_KEYWORDS = (
    "el camino real",
    "stevens creek",
    "homestead rd",
    "capitol expwy",
    "capitol expressway",
    "san tomas expwy",
    "san tomas expressway",
    "montague expwy",
    "montague expressway",
    "lawrence expwy",
    "lawrence expressway",
    "central expwy",
    "central expressway",
    "almaden expwy",
    "almaden expressway",
    "bascom ave",
    "winchester blvd",
    "monterey rd",
    "monterey hwy",
    "tully rd",
    "senter rd",
    "meridian ave",
    "saratoga ave",
    "de anza blvd",
    "wolfe rd",
    "kiely blvd",
    "mathilda ave",
    "calaveras blvd",
    "tasman dr",
    "n first st",
    "north first st",
    "the alameda",
    "story rd",
    "mckee rd",
    "alum rock ave",
)


def estimate_drive_minutes(distance_miles: Optional[float]) -> Optional[int]:
    """Estimate South Bay commute drive time in minutes from straight-line miles."""
    if distance_miles is None:
        return None
    # Road winding factor (~1.25x) + typical South Bay arterial/freeway speed (~24 mph avg)
    road_miles = distance_miles * 1.25
    minutes = max(4, round((road_miles / 24.0) * 60.0))
    return minutes


def classify_road_type(address: Optional[str], raw_text: str = "") -> str:
    """Classify street as 'main_road', 'residential', or 'unknown' from address & narrative."""
    addr_lower = (address or "").lower()
    text_lower = (raw_text or "").lower()
    if any(road in addr_lower for road in _MAIN_ROAD_KEYWORDS):
        return "main_road"
    if any(term in text_lower for term in ("main road", "busy street", "busy road", "expressway", "freeway noise")):
        return "main_road"
    if any(
        suffix in addr_lower
        for suffix in (" ct", " court", " cir", " circle", " pl", " place", " ln", " lane", " way", " ter", " terrace")
    ) or any(term in text_lower for term in ("cul-de-sac", "cul de sac", "quiet street", "quiet residential", "tree-lined")):
        return "residential"
    return "unknown"


# Major South Bay rail corridors: (corridor_name, hard_reject_miles, buffer_penalty_miles, polyline_points)
# Heavy rail / freight corridors use 0.15 mi (~800 ft) hard-no + 0.25 mi horn-buffer penalty;
# VTA light rail uses 0.08 mi (~420 ft) hard-no.
_SOUTH_BAY_RAIL_CORRIDORS: tuple[tuple[str, float, float, tuple[tuple[float, float], ...]], ...] = (
    (
        "Caltrain / UP Peninsula Tracks",
        0.15,
        0.25,
        (
            (37.4430, -122.1650),  # Palo Alto
            (37.4293, -122.1419),  # California Ave
            (37.4073, -122.1072),  # San Antonio
            (37.3944, -122.0760),  # Mountain View
            (37.3784, -122.0308),  # Sunnyvale
            (37.3708, -121.9972),  # Lawrence
            (37.3531, -121.9367),  # Santa Clara
            (37.3423, -121.9146),  # College Park
            (37.3297, -121.9022),  # San Jose Diridon
            (37.3117, -121.8839),  # Tamien
            (37.2842, -121.8422),  # Capitol
            (37.2524, -121.7975),  # Blossom Hill
        ),
    ),
    (
        "UP / ACE / Capitol Corridor Tracks",
        0.15,
        0.25,
        (
            (37.4600, -121.9650),  # Fremont / Drawbridge
            (37.4265, -121.9752),  # Alviso
            (37.4067, -121.9672),  # Great America / Tasman
            (37.3865, -121.9635),  # Lafayette / US-101 crossing
            (37.3670, -121.9500),  # Lafayette / Agnew
            (37.3531, -121.9367),  # Santa Clara junction
        ),
    ),
    (
        "UP Freight / BART Milpitas-Berryessa Tracks",
        0.15,
        0.25,
        (
            (37.4600, -121.9080),  # Warm Springs / Dixon Landing
            (37.4340, -121.8940),  # Milpitas / Calaveras
            (37.4103, -121.8910),  # Milpitas BART / Great Mall
            (37.3875, -121.8825),  # Hostetter / Lundy
            (37.3685, -121.8747),  # Berryessa BART / Flea Market
            (37.3530, -121.8695),  # Mabury / McKee
            (37.3350, -121.8660),  # Santa Clara St / 28th St
            (37.3125, -121.8700),  # Story / Phelan
            (37.3117, -121.8839),  # Tamien junction
        ),
    ),
    (
        "UP Vasona Freight / VTA Green Line Tracks",
        0.12,
        0.20,
        (
            (37.3297, -121.9022),  # Diridon
            (37.3195, -121.9125),  # Race / San Carlos
            (37.3080, -121.9265),  # Fruitdale / Southwest Expwy
            (37.2950, -121.9380),  # Bascom / Hamilton
            (37.2870, -121.9465),  # Downtown Campbell
            (37.2725, -121.9570),  # Winchester / Sunnyoaks
        ),
    ),
    (
        "VTA Light Rail Tracks",
        0.08,
        0.08,
        (
            (37.4130, -122.0255),  # Moffett Park / Tasman
            (37.4040, -121.9810),  # Tasman / Great America
            (37.4045, -121.9450),  # Tasman / N First St
            (37.4105, -121.9160),  # Tasman / Cisco / Alder
            (37.4110, -121.8920),  # Great Mall / Montague
            (37.3880, -121.9300),  # N First St / Orchard
            (37.3740, -121.9195),  # N First St / Metro Airport
            (37.3530, -121.9045),  # N First St / Gish
            (37.3380, -121.8915),  # Downtown SJ 1st/2nd St
        ),
    ),
)

_RAIL_TEXT_RED_FLAGS = (
    "backs up to train tracks",
    "backs to train tracks",
    "next to train tracks",
    "next to the train tracks",
    "adjacent to train tracks",
    "adjacent to railroad",
    "next to railroad",
    "railroad tracks behind",
    "train tracks behind",
    "freight train noise",
    "train horn noise",
)


def _point_to_segment_miles(
    lat: float,
    lon: float,
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
) -> float:
    """Return shortest distance in miles from `(lat, lon)` to line segment `(lat1,lon1)-(lat2,lon2)`."""
    cos_lat = math.cos(math.radians((lat1 + lat2) * 0.5))
    miles_per_deg_lat = 69.0
    miles_per_deg_lon = 69.0 * cos_lat

    px, py = (lon - lon1) * miles_per_deg_lon, (lat - lat1) * miles_per_deg_lat
    dx, dy = (lon2 - lon1) * miles_per_deg_lon, (lat2 - lat1) * miles_per_deg_lat
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-12:
        return math.hypot(px, py)
    t = max(0.0, min(1.0, (px * dx + py * dy) / seg_len_sq))
    proj_x, proj_y = t * dx, t * dy
    return math.hypot(px - proj_x, py - proj_y)


def assess_rail_track_proximity(
    lat: Optional[float],
    lon: Optional[float],
    exact_coords: bool = True,
    raw_text: str = "",
) -> Tuple[bool, Optional[float], Optional[str], int, Optional[str]]:
    """Evaluate proximity to South Bay train/rail tracks.

    Returns `(near_train_tracks_hard_no, nearest_rail_miles, nearest_corridor, buffer_penalty, buffer_reason)`.
    - Only applies coordinate checks when `exact_coords=True` so city-center fallbacks never
      falsely reject a listing.
    - Directly adjacent to tracks (`<= 0.15 mi` heavy rail, `<= 0.08 mi` VTA light rail) -> HARD NO.
    - Inside the heavy-rail horn buffer (`0.15-0.25 mi`) -> `-12` avoided-zone penalty.
    """
    text_lower = (raw_text or "").lower()
    text_flag = any(phrase in text_lower for phrase in _RAIL_TEXT_RED_FLAGS)

    if not exact_coords or lat is None or lon is None:
        if text_flag:
            return True, None, "Train tracks noted in listing", 0, None
        return False, None, None, 0, None

    best_dist: Optional[float] = None
    best_corridor: Optional[str] = None
    hard_no = text_flag
    hard_corridor: Optional[str] = "Train tracks noted in listing" if text_flag else None
    hard_dist: Optional[float] = None
    buffer_penalty = 0
    buffer_reason: Optional[str] = None

    for corridor_name, hard_thresh, buffer_thresh, points in _SOUTH_BAY_RAIL_CORRIDORS:
        corridor_min = min(
            _point_to_segment_miles(lat, lon, points[i][0], points[i][1], points[i + 1][0], points[i + 1][1])
            for i in range(len(points) - 1)
        )
        if best_dist is None or corridor_min < best_dist:
            best_dist = corridor_min
            best_corridor = corridor_name
        if corridor_min <= hard_thresh:
            hard_no = True
            if hard_dist is None or corridor_min < hard_dist:
                hard_dist = corridor_min
                hard_corridor = corridor_name
        elif corridor_min <= buffer_thresh and buffer_penalty == 0:
            buffer_penalty = -12
            buffer_reason = f"Close to {corridor_name} ({corridor_min:.2f} mi)"

    if hard_no:
        return (
            True,
            round(hard_dist if hard_dist is not None else (best_dist or 0.0), 3) if (hard_dist is not None or best_dist is not None) else None,
            hard_corridor or best_corridor,
            0,
            None,
        )

    return (
        False,
        round(best_dist, 3) if best_dist is not None else None,
        best_corridor,
        buffer_penalty,
        buffer_reason,
    )


def nearest_freeway_distance_miles(lat: Optional[float], lon: Optional[float]) -> Optional[float]:
    """Return distance in miles to the nearest major South Bay freeway interchange."""
    if lat is None or lon is None:
        return None
    return min(haversine_miles(lat, lon, fl, fn) for fl, fn in _SOUTH_BAY_FREEWAY_POINTS)


def classify_neighborhood_zone(
    city: Optional[str],
    zip_code: Optional[str],
    lat: Optional[float],
    lon: Optional[float],
    raw_text: str = "",
    exact_coords: bool = True,
) -> Tuple[bool, str, str, int, list[str], Optional[float]]:
    """Return `(is_preferred_area, tier, note, avoided_penalty, avoided_reasons, freeway_miles)`.

    - Preferred areas (North San Jose & Santa Clara) receive a positive boost (`+12` in scorer).
    - Avoided zones (near SCU/SJSU universities, SJC airport flight path, Valley Fair mall
      traffic, South/East SJ, or >2.5 mi from a major freeway) receive negative points!
    - Micro-zone proximity checks (SCU/SJSU/SJC/Valley Fair) only run when `exact_coords=True`
      so coarse city-center fallbacks never falsely flag a listing as next to SJSU.
    """
    city_lower = (city or "").strip().lower()
    zip_clean = (zip_code or "").strip()
    text_lower = (raw_text or "").lower()

    penalty = 0
    reasons: list[str] = []
    fwy_miles = nearest_freeway_distance_miles(lat, lon) if exact_coords else None

    # 1. Check specific avoided proximity zones ONLY when we have real geocoded coordinates
    if exact_coords and lat is not None and lon is not None:
        scu_dist = haversine_miles(lat, lon, _SCU_COORDS[0], _SCU_COORDS[1])
        if scu_dist <= 0.9:
            penalty -= 15
            reasons.append(f"Near SCU university ({scu_dist:.2f} mi)")

        sjsu_dist = haversine_miles(lat, lon, _SJSU_COORDS[0], _SJSU_COORDS[1])
        if sjsu_dist <= 0.85:
            penalty -= 15
            reasons.append(f"Near SJSU university ({sjsu_dist:.2f} mi)")

        sjc_dist = haversine_miles(lat, lon, _SJC_AIRPORT_COORDS[0], _SJC_AIRPORT_COORDS[1])
        if sjc_dist <= 1.25:
            penalty -= 15
            reasons.append(f"Near SJC airport ({sjc_dist:.2f} mi)")

        vf_dist = haversine_miles(lat, lon, _VALLEY_FAIR_COORDS[0], _VALLEY_FAIR_COORDS[1])
        if vf_dist <= 0.75:
            penalty -= 10
            reasons.append(f"Near Valley Fair / Santana Row ({vf_dist:.2f} mi)")

    # 2. Check freeway access (away from freeway > 2.5 mi adds commute friction)
    if fwy_miles is not None and fwy_miles > 2.5:
        penalty -= 8
        reasons.append(f"Far from freeway ({fwy_miles:.1f} mi)")

    # 2b. Check heavy-rail horn buffer (0.15-0.25 mi gets negative points; <=0.15 mi is a hard-no in scorer)
    _, _, _, rail_buf_pen, rail_buf_reason = assess_rail_track_proximity(
        lat, lon, exact_coords=exact_coords, raw_text=raw_text
    )
    if rail_buf_pen < 0 and rail_buf_reason:
        penalty += rail_buf_pen
        reasons.append(rail_buf_reason)

    # 3. Check South San Jose / East San Jose
    is_south_sj = (
        zip_clean in _SOUTH_SJ_ZIPS
        or any(k in text_lower for k in ("silver creek", "santa teresa", "blossom valley", "south san jose"))
        or (lat is not None and lat < 37.275 and "campbell" not in city_lower)
    )
    is_east_sj = (
        zip_clean in _EAST_SJ_ZIPS
        or "east san jose" in text_lower
        or (lat is not None and lon is not None and lon > -121.845 and lat < 37.375 and "milpitas" not in city_lower)
    )

    if is_south_sj:
        penalty -= 10
        reasons.append("South San Jose")
    elif is_east_sj:
        penalty -= 10
        reasons.append("East San Jose")

    # Cap total avoided-zone penalty at -30 so scores stay readable
    penalty = max(-30, penalty)

    if reasons:
        return False, "Avoided", " · ".join(reasons), penalty, reasons, fwy_miles

    # 4. Check Kyle & Cindy's preferred areas (only when not inside an avoided zone)
    if zip_clean in _NORTH_SJ_ZIPS or "rivermark" in text_lower or "north san jose" in text_lower:
        return True, "Preferred", "Preferred: North San Jose / Rivermark", 0, [], fwy_miles

    for key, label in _PREFERRED_CITIES.items():
        if key in city_lower:
            return True, "Preferred", f"Preferred: {label}", 0, [], fwy_miles

    if "santa clara" in city_lower:
        return True, "Preferred", "Preferred: North Santa Clara", 0, [], fwy_miles

    if lat is not None and lat >= 37.372 and lon is not None and -121.97 <= lon <= -121.87:
        return True, "Preferred", "Preferred: North San Jose", 0, [], fwy_miles

    return False, "Standard", f"{city or 'South Bay'} (Standard)", 0, [], fwy_miles


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate great-circle distance between two coordinates in statute miles."""
    earth_radius_miles = 3958.7613
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return round(earth_radius_miles * c, 2)


def _build_geocode_query(parsed: ParsedRentalListing) -> Optional[str]:
    """Assemble a clean geocoding query string from available address parts."""
    parts = [p for p in (parsed.address, parsed.city, parsed.state or "CA", parsed.zip_code) if p]
    if not parts:
        return None
    if parsed.address is None and parsed.city is None:
        return None
    return ", ".join(parts) + ", USA"


def _analyze_text_safety_signals(parsed: ParsedRentalListing, raw_text: str) -> Tuple[bool, bool]:
    """Return `(has_walkable_signal, has_safety_red_flag)` from listing narrative."""
    combined = " ".join(
        [
            raw_text or "",
            parsed.llm_summary or "",
            " ".join(parsed.llm_pros),
            " ".join(parsed.llm_cons_and_red_flags),
        ]
    ).lower()
    has_walkable = any(term in combined for term in WALKABLE_POSITIVE_TERMS)
    has_red_flag = any(term in combined for term in SAFETY_RED_FLAG_TERMS)
    return has_walkable, has_red_flag


async def _geocode_arcgis(
    client: httpx.AsyncClient,
    query: str,
) -> Optional[Tuple[float, float]]:
    """Resolve an address string into rooftop `(latitude, longitude)` via free ArcGIS GeocodeServer."""
    response = await client.get(
        "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates",
        params={"SingleLine": query, "f": "json", "maxLocations": 1, "countryCode": "USA"},
    )
    response.raise_for_status()
    payload = response.json()
    candidates = payload.get("candidates") or []
    if not candidates:
        return None
    best = candidates[0]
    if float(best.get("score", 0)) < 75.0:
        return None
    loc = best.get("location") or {}
    if loc.get("y") is None or loc.get("x") is None:
        return None
    return float(loc["y"]), float(loc["x"])


async def _geocode_nominatim(
    client: httpx.AsyncClient,
    query: str,
) -> Optional[Tuple[float, float]]:
    """Resolve an address string into `(latitude, longitude)` via Nominatim."""
    response = await client.get(
        "https://nominatim.openstreetmap.org/search",
        params={"q": query, "format": "json", "limit": 1, "countrycodes": "us"},
    )
    response.raise_for_status()
    payload = response.json()
    if not payload:
        return None
    return float(payload[0]["lat"]), float(payload[0]["lon"])


async def geocode_street_address(
    client: httpx.AsyncClient,
    query: str,
) -> Tuple[Optional[Tuple[float, float]], str]:
    """Try ArcGIS rooftop geocoder first, then fall back to OpenStreetMap Nominatim."""
    try:
        coords = await _geocode_arcgis(client, query)
        if coords is not None:
            return coords, "arcgis"
    except Exception as exc:
        logger.debug("ArcGIS geocode failed for %r: %s", query, exc)

    try:
        coords = await _geocode_nominatim(client, query)
        if coords is not None:
            return coords, "openstreetmap"
    except Exception as exc:
        logger.debug("Nominatim geocode failed for %r: %s", query, exc)

    return None, "heuristic"


async def _find_nearby_parks_overpass(
    client: httpx.AsyncClient,
    lat: float,
    lon: float,
    radius_miles: float,
) -> list[Tuple[str, float]]:
    """Query Overpass API for named parks / dog parks within `radius_miles`."""
    radius_meters = int(radius_miles * 1609.34)
    query = (
        f"[out:json][timeout:8];"
        f"("
        f'node["leisure"~"^(park|dog_park|nature_reserve)$"](around:{radius_meters},{lat},{lon});'
        f'way["leisure"~"^(park|dog_park|nature_reserve)$"](around:{radius_meters},{lat},{lon});'
        f");"
        f"out center 25;"
    )
    response = await client.post(
        "https://overpass-api.de/api/interpreter",
        data={"data": query},
    )
    response.raise_for_status()
    data = response.json()

    parks: dict[str, float] = {}
    for element in data.get("elements", []):
        tags = element.get("tags") or {}
        name = tags.get("name")
        if not name:
            continue
        el_lat = element.get("lat") or (element.get("center") or {}).get("lat")
        el_lon = element.get("lon") or (element.get("center") or {}).get("lon")
        if el_lat is None or el_lon is None:
            continue
        dist = haversine_miles(lat, lon, float(el_lat), float(el_lon))
        if name not in parks or dist < parks[name]:
            parks[name] = dist

    return sorted(parks.items(), key=lambda item: item[1])


async def assess_walkability_and_location(
    parsed: ParsedRentalListing,
    raw_text: str = "",
    settings: Optional[Settings] = None,
) -> WalkabilityAssessment:
    """Evaluate South Bay focus, Micron commute distance, and walkable/driveable parks."""
    cfg = settings or get_settings()
    has_walkable_text, has_safety_red_flag = _analyze_text_safety_signals(parsed, raw_text)

    city_lower = (parsed.city or "").lower()
    in_north_sj_hint = (
        "north san jose" in city_lower
        or "north san jose" in raw_text.lower()
        or (parsed.zip_code in {"95131", "95134", "95132", "95054"})
    )

    query = _build_geocode_query(parsed)
    road_type = classify_road_type(parsed.address, raw_text)
    if not query:
        is_pref, tier, note, avoid_pen, avoid_reasons, fwy_mi = classify_neighborhood_zone(
            parsed.city, parsed.zip_code, None, None, raw_text
        )
        return WalkabilityAssessment(
            in_north_san_jose_focus=in_north_sj_hint,
            is_preferred_area=is_pref,
            neighborhood_tier=tier,
            neighborhood_note=note,
            avoided_zone_penalty=avoid_pen,
            avoided_zone_reasons=avoid_reasons,
            nearest_freeway_miles=fwy_mi,
            road_type=road_type,
            has_walkable_or_short_drive_park=True if has_walkable_text else None,
            safety_assessment=(
                "Safety concern noted in listing text"
                if has_safety_red_flag
                else (
                    "Walkable/park cues found in text (no street address to geocode)"
                    if has_walkable_text
                    else "Address unavailable for OpenStreetMap park verification"
                )
            ),
            lookup_source="heuristic",
        )

    cache_key = f"{query.lower()}|{cfg.walkable_park_radius_miles}|{cfg.driveable_park_radius_miles}"
    if cfg.enable_geo_lookup and cache_key in _GEO_CACHE:
        return _GEO_CACHE[cache_key].model_copy(deep=True)

    if cfg.enable_geo_lookup:
        headers = {"User-Agent": "Rentora-SouthBay-RentalPipeline/1.0 (local-research-app)"}
        try:
            async with httpx.AsyncClient(
                timeout=cfg.geo_timeout_seconds,
                headers=headers,
                verify=build_ssl_context(),
            ) as client:
                coords, geo_source = await geocode_street_address(client, query)
                if coords is not None:
                    lat, lon = coords
                    micron_dist = haversine_miles(lat, lon, cfg.micron_lat, cfg.micron_lon)
                    in_focus = in_north_sj_hint or micron_dist <= 5.0

                    # Isolate Overpass park query so Overpass rate-limits NEVER discard rooftop coords!
                    parks: list[Tuple[str, float]] = []
                    try:
                        parks = await _find_nearby_parks_overpass(
                            client,
                            lat,
                            lon,
                            cfg.driveable_park_radius_miles,
                        )
                    except Exception as park_exc:
                        logger.debug("Overpass park lookup skipped for %r: %s", query, park_exc)

                    nearest_name = parks[0][0] if parks else None
                    nearest_dist = parks[0][1] if parks else None
                    walkable_parks = [p for p in parks if p[1] <= cfg.walkable_park_radius_miles]
                    has_park: Optional[bool] = True if parks else (True if has_walkable_text else None)

                    if has_safety_red_flag:
                        safety_msg = "Potential neighborhood/safety red flag detected in listing text"
                    elif walkable_parks:
                        safety_msg = (
                            f"Walkable park access verified: {walkable_parks[0][0]} "
                            f"({walkable_parks[0][1]:.2f} mi)"
                        )
                    elif parks:
                        safety_msg = (
                            f"Short-drive (<5 min) park nearby: {nearest_name} ({nearest_dist:.2f} mi)"
                        )
                    elif has_walkable_text:
                        safety_msg = "Walkable/park cues detected in listing text"
                    else:
                        safety_msg = (
                            f"No OSM parks tagged within {cfg.driveable_park_radius_miles:.1f} mi; "
                            "verify map manually"
                        )

                    is_pref, tier, note, avoid_pen, avoid_reasons, fwy_mi = classify_neighborhood_zone(
                        parsed.city, parsed.zip_code, lat, lon, raw_text, exact_coords=True
                    )
                    near_rail, rail_mi, rail_corridor, _, _ = assess_rail_track_proximity(
                        lat, lon, exact_coords=True, raw_text=raw_text
                    )
                    assessment = WalkabilityAssessment(
                        latitude=lat,
                        longitude=lon,
                        micron_distance_miles=micron_dist,
                        micron_drive_minutes=estimate_drive_minutes(micron_dist),
                        in_north_san_jose_focus=in_focus,
                        is_preferred_area=is_pref,
                        neighborhood_tier=tier,
                        neighborhood_note=note,
                        avoided_zone_penalty=avoid_pen,
                        avoided_zone_reasons=avoid_reasons,
                        nearest_freeway_miles=fwy_mi,
                        near_train_tracks=near_rail,
                        nearest_rail_miles=rail_mi,
                        nearest_rail_corridor=rail_corridor,
                        road_type=road_type,
                        nearby_parks=[f"{name} ({dist:.2f} mi)" for name, dist in parks[:6]],
                        nearest_park_name=nearest_name,
                        nearest_park_distance_miles=nearest_dist,
                        has_walkable_or_short_drive_park=has_park,
                        safety_assessment=safety_msg,
                        lookup_source=geo_source,
                    )
                    _GEO_CACHE[cache_key] = assessment
                    return assessment
        except Exception as exc:
            logger.info("Geo lookup fallback for %r: %s", query, exc)

    # Heuristic fallback when geo lookup is disabled or address could not be geocoded
    fallback_ll = fallback_city_coords(parsed.city, parsed.zip_code)
    est_lat = fallback_ll[0] if fallback_ll else None
    est_lon = fallback_ll[1] if fallback_ll else None
    if est_lat is not None and est_lon is not None:
        est_micron_dist = haversine_miles(est_lat, est_lon, cfg.micron_lat, cfg.micron_lon)
    elif in_north_sj_hint:
        est_micron_dist = 2.5
    elif re.search(r"\b(santa clara|milpitas)\b", city_lower):
        est_micron_dist = 4.5
    elif "san jose" in city_lower or "sunnyvale" in city_lower:
        est_micron_dist = 7.5
    else:
        est_micron_dist = None

    is_pref, tier, note, avoid_pen, avoid_reasons, fwy_mi = classify_neighborhood_zone(
        parsed.city, parsed.zip_code, est_lat, est_lon, raw_text, exact_coords=False
    )
    near_rail, rail_mi, rail_corridor, _, _ = assess_rail_track_proximity(
        est_lat, est_lon, exact_coords=False, raw_text=raw_text
    )

    return WalkabilityAssessment(
        latitude=est_lat,
        longitude=est_lon,
        micron_distance_miles=est_micron_dist,
        micron_drive_minutes=estimate_drive_minutes(est_micron_dist),
        in_north_san_jose_focus=in_north_sj_hint or (est_micron_dist is not None and est_micron_dist <= 5.0),
        is_preferred_area=is_pref,
        neighborhood_tier=tier,
        neighborhood_note=note,
        avoided_zone_penalty=avoid_pen,
        avoided_zone_reasons=avoid_reasons,
        nearest_freeway_miles=fwy_mi,
        near_train_tracks=near_rail,
        nearest_rail_miles=rail_mi,
        nearest_rail_corridor=rail_corridor,
        road_type=road_type,
        has_walkable_or_short_drive_park=True if has_walkable_text else None,
        safety_assessment=(
            "Potential safety concern noted in listing text"
            if has_safety_red_flag
            else (
                "Walkable/park cues detected in listing text (OSM lookup skipped/unavailable)"
                if has_walkable_text
                else "OSM lookup skipped/unavailable; verify park distance manually"
            )
        ),
        lookup_source="heuristic",
    )
