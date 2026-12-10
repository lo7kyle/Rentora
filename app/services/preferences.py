"""Persistent Search Criteria & Dynamic Multi-Site URL Builder.

Allows Kyle & Cindy to change target city/ZIP, mileage radius, budget, beds/baths,
Toto's weight limit, home types, and enabled websites directly from the dashboard
without editing `.env` or restarting the server.
"""

import json
import re
from typing import Optional
from urllib.parse import quote_plus

from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.models import SearchPreferences
from app.schemas import SearchPreferencesSchema

# Known Redfin city IDs for South Bay / Silicon Valley municipalities
REDFIN_CITY_IDS = {
    "san jose": ("17420", "San-Jose"),
    "north san jose": ("17420", "San-Jose"),
    "santa clara": ("17675", "Santa-Clara"),
    "sunnyvale": ("19457", "Sunnyvale"),
    "milpitas": ("12204", "Milpitas"),
    "mountain view": ("12739", "Mountain-View"),
    "campbell": ("2562", "Campbell"),
    "cupertino": ("4561", "Cupertino"),
    "los gatos": ("11250", "Los-Gatos"),
    "saratoga": ("17758", "Saratoga"),
    "palo alto": ("14325", "Palo-Alto"),
    "fremont": ("6671", "Fremont"),
}


def get_or_create_preferences(
    db: Session,
    settings: Optional[Settings] = None,
) -> SearchPreferences:
    """Return the singleton SearchPreferences row, initializing from `.env` if absent."""
    cfg = settings or get_settings()
    row = db.query(SearchPreferences).filter(SearchPreferences.id == 1).first()
    if row is None:
        row = SearchPreferences(
            id=1,
            location_query="North San Jose, CA",
            radius_miles=10.0,
            center_lat=cfg.micron_lat,
            center_lon=cfg.micron_lon,
            max_monthly_rent=cfg.max_monthly_rent,
            min_bedrooms=cfg.min_bedrooms,
            min_bathrooms=cfg.min_bathrooms,
            toto_weight_lbs=cfg.toto_weight_lbs,
            dogs_required=True,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def preferences_to_schema(row: SearchPreferences) -> SearchPreferencesSchema:
    """Convert ORM SearchPreferences into Pydantic schema."""
    return SearchPreferencesSchema(
        location_query=row.location_query,
        radius_miles=row.radius_miles,
        center_lat=row.center_lat,
        center_lon=row.center_lon,
        max_monthly_rent=row.max_monthly_rent,
        min_bedrooms=row.min_bedrooms,
        min_bathrooms=row.min_bathrooms,
        toto_weight_lbs=row.toto_weight_lbs,
        dogs_required=row.dogs_required,
        home_types=json.loads(row.home_types_json or "[]"),
        enabled_platforms=json.loads(row.enabled_platforms_json or "[]"),
        schedule_cooldown_minutes=row.schedule_cooldown_minutes,
        max_listings_per_source=row.max_listings_per_source or 8,
        last_refresh_at=row.last_refresh_at,
    )


def apply_preferences_to_settings(
    base_settings: Settings,
    prefs: SearchPreferences,
) -> Settings:
    """Return a runtime Settings copy overridden with the user's saved UI criteria."""
    return base_settings.model_copy(
        update={
            "max_monthly_rent": prefs.max_monthly_rent,
            "min_bedrooms": prefs.min_bedrooms,
            "min_bathrooms": prefs.min_bathrooms,
            "toto_weight_lbs": prefs.toto_weight_lbs,
        }
    )


def _slugify_city(city: str) -> str:
    cleaned = re.sub(r"[^a-z0-9\s\-]", "", city.strip().lower())
    return re.sub(r"\s+", "-", cleaned).strip("-") or "san-jose"


def build_dynamic_location_sources(
    city: str,
    state: str,
    zip_code: Optional[str],
    radius_miles: float,
    prefs: SearchPreferences,
    selected_platforms: set[str],
) -> list[dict[str, str]]:
    """Generate targeted search URLs (Houses/Townhomes AND Apartments) for any city, ZIP, or map area."""
    max_rent = int(prefs.max_monthly_rent)
    min_beds = int(prefs.min_bedrooms)
    min_baths = int(prefs.min_bathrooms)
    dogs = prefs.dogs_required
    city_clean = city.strip() or "San Jose"
    state_lower = (state or "CA").strip().lower()
    city_slug = _slugify_city(city_clean)
    radius_int = max(1, min(50, int(round(radius_miles))))

    home_types = set(json.loads(prefs.home_types_json or "[]"))
    want_houses = (not home_types) or bool(
        home_types & {"SINGLE_FAMILY", "TOWNHOUSE", "CONDO", "DUPLEX"}
    )
    want_apartments = (not home_types) or ("APARTMENT" in home_types)

    sources: list[dict[str, str]] = []
    enabled_lower = {p.lower() for p in selected_platforms}

    if "craigslist" in enabled_lower:
        cl_base = [
            f"min_bedrooms={min_beds}",
            f"max_price={max_rent}",
            f"search_distance={radius_int}",
        ]
        if dogs:
            cl_base.append("pets_dog=1")
        if zip_code and re.fullmatch(r"\d{5}", zip_code):
            cl_base.append(f"postal={zip_code}")
        else:
            cl_base.append(f"query={quote_plus(city_clean)}")

        if want_houses:
            # housing_type: 6=house, 9=townhouse, 2=condo, 3=duplex
            cl_house_params = cl_base + [
                "housing_type=6",
                "housing_type=9",
                "housing_type=2",
                "housing_type=3",
            ]
            sources.append(
                {
                    "name": f"Craigslist Houses/TH — {zip_code or city_clean} ({radius_int} mi)",
                    "source_type": "search_url",
                    "target": f"https://sfbay.craigslist.org/search/sby/apa?{'&'.join(cl_house_params)}",
                    "platform": "Craigslist",
                }
            )
        if want_apartments:
            sources.append(
                {
                    "name": f"Craigslist Apts — {zip_code or city_clean} ({radius_int} mi)",
                    "source_type": "search_url",
                    "target": f"https://sfbay.craigslist.org/search/sby/apa?{'&'.join(cl_base)}",
                    "platform": "Craigslist",
                }
            )

    if "zumper" in enabled_lower:
        pet_seg = "/pet-friendly" if dogs else ""
        if want_houses:
            sources.append(
                {
                    "name": f"Zumper Houses/TH — {city_clean}, {state.upper()} ({min_beds}+bd)",
                    "source_type": "search_url",
                    "target": f"https://www.zumper.com/houses-for-rent/{city_slug}-{state_lower}/{min_beds}-beds/under-{max_rent}{pet_seg}",
                    "platform": "Zumper",
                }
            )
        if want_apartments:
            sources.append(
                {
                    "name": f"Zumper Apts — {city_clean}, {state.upper()} ({min_beds}+bd)",
                    "source_type": "search_url",
                    "target": f"https://www.zumper.com/apartments-for-rent/{city_slug}-{state_lower}/{min_beds}-beds/under-{max_rent}{pet_seg}",
                    "platform": "Zumper",
                }
            )

    if "redfin" in enabled_lower:
        price_k = f"{max_rent / 1000:.1f}k".rstrip("0").rstrip(".")
        dog_part = ",dogs-allowed" if dogs else ""
        base_filter = f"max-price={price_k},min-beds={min_beds},min-baths={min_baths}{dog_part}"
        city_key = city_clean.lower()
        if zip_code and re.fullmatch(r"\d{5}", zip_code):
            redfin_prefix = f"https://www.redfin.com/zipcode/{zip_code}/apartments-for-rent/filter"
        elif city_key in REDFIN_CITY_IDS:
            cid, cname = REDFIN_CITY_IDS[city_key]
            redfin_prefix = f"https://www.redfin.com/city/{cid}/CA/{cname}/apartments-for-rent/filter"
        else:
            redfin_prefix = "https://www.redfin.com/city/17420/CA/San-Jose/apartments-for-rent/filter"

        if want_houses:
            sources.append(
                {
                    "name": f"Redfin Houses/TH/Condos — {zip_code or city_clean}",
                    "source_type": "search_url",
                    "target": f"{redfin_prefix}/property-type=house+townhouse+condo,{base_filter}",
                    "platform": "Redfin",
                }
            )
        if want_apartments:
            sources.append(
                {
                    "name": f"Redfin Apts — {zip_code or city_clean}",
                    "source_type": "search_url",
                    "target": f"{redfin_prefix}/{base_filter}",
                    "platform": "Redfin",
                }
            )

    if "rent.com" in enabled_lower:
        dog_seg = "_pet-friendly" if dogs else ""
        if want_houses:
            sources.append(
                {
                    "name": f"Rent.com Houses — {city_clean}, {state.upper()}",
                    "source_type": "search_url",
                    "target": f"https://www.rent.com/california/{city_slug}-houses/{min_beds}-bedroom_{min_baths}-bathroom_max-price-{max_rent}{dog_seg}",
                    "platform": "Rent.com",
                }
            )
        if want_apartments:
            sources.append(
                {
                    "name": f"Rent.com Apts — {city_clean}, {state.upper()}",
                    "source_type": "search_url",
                    "target": f"https://www.rent.com/california/{city_slug}-apartments/{min_beds}-bedroom_{min_baths}-bathroom_max-price-{max_rent}{dog_seg}",
                    "platform": "Rent.com",
                }
            )

    if "padmapper" in enabled_lower:
        dog_seg = "/dog-friendly" if dogs else ""
        sources.append(
            {
                "name": f"PadMapper — {city_clean}, {state.upper()}",
                "source_type": "search_url",
                "target": f"https://www.padmapper.com/apartments/{city_slug}-{state_lower}/{min_beds}-beds{dog_seg}/under-{max_rent}",
                "platform": "PadMapper",
            }
        )

    if "ziprent" in enabled_lower:
        sources.append(
            {
                "name": f"ZipRent — {city_clean}, {state.upper()}",
                "source_type": "search_url",
                "target": "https://ziprent.com/listings",
                "platform": "ZipRent",
            }
        )

    return sources
