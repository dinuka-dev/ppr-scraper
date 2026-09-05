"""Map validated Allsop source data to the canonical listing contract."""

from datetime import UTC, datetime
from typing import Any

from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources.allsop import config
from ppr_scraper.sources.allsop.models import AllsopLot
from ppr_scraper.sources.allsop.parsing import (
    normalize_status,
    normalize_tenure,
    parse_building_size,
    parse_price_evidence,
    parse_site_area_acres,
)
from ppr_scraper.sources.allsop.review_evidence import (
    address,
    canonical_region,
    classify_property,
    coordinates,
    description_text,
    key_features,
    local_authority,
    parking_evidence,
    postcode,
    primary_image_url,
    property_type,
    source_updated_at,
)

ELIGIBLE_STATUSES = frozenset({"available", "under_offer"})


def map_catalogue_listing(lot: AllsopLot) -> CanonicalListing | None:
    """Map one lot for a full run, or return None when it is out of scope.

    Each gate is deliberately separate so that a rejection reason stays obvious.
    Unverified prices and incomplete building-size evidence are rejected here;
    fetch-only mapping still represents them.
    """
    version = lot.version
    if not _is_commercial_auction_lot(version):
        return None
    if not parse_price_evidence(version).is_within(config.PRICE_MIN, config.PRICE_MAX):
        return None
    if not parse_building_size(version).is_within(config.MAX_SIZE_SQ_FT):
        return None

    listing = map_listing(lot)
    if listing.status not in ELIGIBLE_STATUSES:
        return None
    if listing.region is None or listing.sector is None:
        return None
    return listing


def map_listing(lot: AllsopLot) -> CanonicalListing:
    """Build a fetch-only listing while preserving uncertain optional facts."""
    version = lot.version
    lot_data = version.get("lot")
    if not isinstance(lot_data, dict):
        lot_data = {}

    price = parse_price_evidence(version)
    building_size = parse_building_size(version)
    display_address = address(version)
    status = normalize_status(
        version.get("allsop_lotstatus"),
        show_on_website=lot_data.get("show_on_website", True),
    )
    if status == "available" and (
        display_address is None or building_size.square_feet is None
    ):
        status = "unknown"

    latitude, longitude = coordinates(version)
    sector, sub_sector = classify_property(version)
    parking_spaces, parking_description = parking_evidence(version)

    return CanonicalListing(
        source="allsop",
        source_listing_id=lot.listing_id,
        listing_url=config.public_lot_url(lot.lot_reference),
        observed_at=_utc_now(),
        status=status,
        listed_at=None,
        source_updated_at=source_updated_at(version),
        address=display_address,
        postcode=postcode(version),
        local_authority=local_authority(version),
        region=canonical_region(version),
        latitude=latitude,
        longitude=longitude,
        sector=sector,
        sub_sector=sub_sector,
        property_type=property_type(version),
        transaction_type="buy",
        tenure=normalize_tenure(_tenure_text(version)),
        price=price.lower if price.verified else None,
        price_qualifier=price.qualifier,
        property_size_sqft=building_size.square_feet,
        site_area_acres=parse_site_area_acres(version),
        parking_spaces=parking_spaces,
        parking_description=parking_description,
        description=description_text(version),
        key_features=key_features(version),
        image_url=primary_image_url(version),
    )


def _is_commercial_auction_lot(version: dict[str, Any]) -> bool:
    """Full runs cover lots sold at Allsop's commercial auctions only."""
    catalogue = str(version.get("lot_type") or "").strip().casefold()
    if catalogue != config.COMMERCIAL_CATALOGUE:
        return False
    # Private-treaty and leasing stock belongs to no auction.
    auction_id = version.get("allsop_auctionid")
    return isinstance(auction_id, str) and bool(auction_id.strip())


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _tenure_text(version: dict[str, object]) -> object:
    direct = version.get("allsop_propertytenure")
    if isinstance(direct, str) and direct.strip():
        return direct
    bullets = version.get("tenure_bullets")
    if isinstance(bullets, list):
        for bullet in bullets:
            if isinstance(bullet, dict) and bullet.get("value"):
                return bullet["value"]
    return None
