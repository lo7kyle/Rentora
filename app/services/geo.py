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
    "95134": (37.4050, -121.9460, "San Jose", "CA"),
    "95131": (37.3861, -121.8995, "San Jose", "CA"),
    "95132": (37.4055, -121.8630, "San Jose", "CA"),
    "95050": (37.3510, -121.9550, "Santa Clara", "CA"),
    "95051": (37.3490, -121.9820, "Santa Clara", "CA"),
    "95054": (37.3920, -121.9620, "Santa Clara", "CA"),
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
    if not query:
        return WalkabilityAssessment(
            in_north_san_jose_focus=in_north_sj_hint,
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
                coords = await _geocode_nominatim(client, query)
                if coords is not None:
                    lat, lon = coords
                    micron_dist = haversine_miles(lat, lon, cfg.micron_lat, cfg.micron_lon)
                    in_focus = in_north_sj_hint or micron_dist <= 5.0

                    parks = await _find_nearby_parks_overpass(
                        client,
                        lat,
                        lon,
                        cfg.driveable_park_radius_miles,
                    )
                    nearest_name = parks[0][0] if parks else None
                    nearest_dist = parks[0][1] if parks else None
                    walkable_parks = [p for p in parks if p[1] <= cfg.walkable_park_radius_miles]
                    has_park = bool(parks)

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
                    else:
                        safety_msg = (
                            f"No OSM parks tagged within {cfg.driveable_park_radius_miles:.1f} mi; "
                            "verify map manually"
                        )

                    assessment = WalkabilityAssessment(
                        latitude=lat,
                        longitude=lon,
                        micron_distance_miles=micron_dist,
                        in_north_san_jose_focus=in_focus,
                        nearby_parks=[f"{name} ({dist:.2f} mi)" for name, dist in parks[:6]],
                        nearest_park_name=nearest_name,
                        nearest_park_distance_miles=nearest_dist,
                        has_walkable_or_short_drive_park=has_park,
                        safety_assessment=safety_msg,
                        lookup_source="openstreetmap",
                    )
                    _GEO_CACHE[cache_key] = assessment
                    return assessment
        except Exception as exc:
            logger.info("OSM geo lookup fallback for %r: %s", query, exc)

    # Heuristic fallback when geo lookup is disabled or rate-limited/offline
    est_micron_dist: Optional[float] = None
    if in_north_sj_hint:
        est_micron_dist = 2.5
    elif re.search(r"\b(santa clara|milpitas)\b", city_lower):
        est_micron_dist = 4.5
    elif "san jose" in city_lower or "sunnyvale" in city_lower:
        est_micron_dist = 7.5

    return WalkabilityAssessment(
        micron_distance_miles=est_micron_dist,
        in_north_san_jose_focus=in_north_sj_hint or (est_micron_dist is not None and est_micron_dist <= 5.0),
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
