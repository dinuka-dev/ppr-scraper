"""Pure parsing helpers for LSH listing pages and sitemaps."""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ElementTree
from typing import Any
from urllib.parse import urljoin, urlsplit

from scrapling import Selector

from ppr_scraper.sources.lsh.config import BASE_URL

_LISTING_URL_ID = re.compile(r"/find/properties/(?:[^/]+/){1,2}(\d+)/?$")


class LshPageParseError(ValueError):
    """An LSH response did not contain the expected page structure."""


class LshListingUnusableError(LshPageParseError):
    """An LSH listing page is intact but carries nothing worth keeping."""


def parse_detail_page(page: Any) -> dict[str, Any]:
    """Extract the source-specific facts needed to build a canonical listing."""
    selector = _as_selector(page)

    hero_caption = _first_element_text(
        selector, ".hero-details__content p.tera.bold.caps"
    )
    status = parse_availability_status(hero_caption)
    if status is None:
        raise LshListingUnusableError("Listing page has an unrecognised availability")

    title_elements = selector.css("h1.hero-details__title")
    if not title_elements:
        raise LshPageParseError("Listing page is missing its title")

    address = _listing_address(selector, title_elements[0])
    overview = _parse_overview(selector)
    description = _join_paragraphs(
        selector.css("#overview .table-cell.module--reverse p.ws-pl")
    )
    key_features = _paragraph_texts(
        selector.css("#summary ul.line-height--default li p")
    )

    latitude, longitude = _coordinates(selector)
    image_url = _first_image_url(selector)

    return {
        "status": status,
        "address": address,
        "postcode": extract_postcode(address),
        "latitude": latitude,
        "longitude": longitude,
        "tenure": overview["tenure"],
        "price_text": overview["price_text"],
        "size_text": overview["size_text"],
        "type_labels": overview["type_labels"],
        "description": description,
        "key_features": key_features,
        "image_url": image_url,
    }


def parse_search_results(payload: Any) -> tuple[list[dict[str, Any]], bool]:
    """Return one search page's candidate cards and whether more pages remain."""
    if not isinstance(payload, dict):
        raise LshPageParseError("Search response was not an object")

    results_html = payload.get("ResultsHtml")
    if results_html is not None and not isinstance(results_html, str):
        raise LshPageParseError("Search response carried invalid result markup")

    cards = _parse_result_cards(results_html or "")
    return cards, bool(payload.get("HasMoreResults"))


def listing_id_from_url(url: str) -> str | None:
    """Return the trailing numeric segment that identifies an LSH listing."""
    path = urlsplit(url).path.rstrip("/")
    match = _LISTING_URL_ID.search(path)
    return match.group(1) if match else None


def parse_sitemap(xml: str | bytes) -> dict[str, str | None]:
    """Return each indexed listing URL and its optional last-modified value."""
    try:
        root = ElementTree.fromstring(xml)
    except (ElementTree.ParseError, TypeError) as error:
        raise LshPageParseError("Sitemap contains invalid XML") from error

    entries: dict[str, str | None] = {}
    for url_element in root.iter():
        if _local_name(url_element.tag) != "url":
            continue

        location = _child_text(url_element, "loc")
        if not location:
            continue
        entries[location] = _child_text(url_element, "lastmod") or None
    return entries


def parse_availability_status(status_text: str | None) -> str | None:
    """Map an LSH hero caption to the canonical availability vocabulary."""
    text = (status_text or "").strip().lower()
    if "under offer" in text:
        return "under_offer"
    if any(phrase in text for phrase in ("sold", "withdrawn", "let agreed")):
        return "unavailable"
    if "for sale" in text:
        return "available"
    return None


def extract_postcode(address_text: str | None) -> str | None:
    """Return a normalized UK postcode found in an address."""
    if not address_text:
        return None
    match = re.search(
        r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\b",
        address_text,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    compact = re.sub(r"\s+", "", match.group(1).upper())
    return f"{compact[:-3]} {compact[-3:]}"


def _parse_result_cards(results_html: str) -> list[dict[str, Any]]:
    if not results_html.strip():
        return []

    cards: list[dict[str, Any]] = []
    for element in Selector(results_html).css("a[data-property-ref]"):
        href = getattr(element, "attrib", {}).get("href")
        if not isinstance(href, str) or not href.strip():
            continue

        listing_url = urljoin(BASE_URL, href.strip())
        listing_id = listing_id_from_url(listing_url)
        if listing_id is None:
            continue

        paragraphs = element.css(".property__content p")
        images = element.css("img")
        thumbnail_url = getattr(images[0], "attrib", {}).get("src") if images else None

        cards.append(
            {
                "listing_id": listing_id,
                "url": listing_url,
                "caption": _first_element_text(
                    element, ".property__content p.bold.caps"
                ),
                "cardAddress": (
                    _clean_text(_element_text(paragraphs[-1])) if paragraphs else ""
                ),
                "thumbnailUrl": thumbnail_url,
            }
        )
    return cards


def _as_selector(page: Any) -> Any:
    if callable(getattr(page, "css", None)):
        return page
    return Selector(_response_body(page))


def _response_body(page: Any) -> str:
    body = getattr(page, "body", None)
    if isinstance(body, bytes):
        return body.decode(getattr(page, "encoding", None) or "utf-8", errors="replace")
    if isinstance(body, str):
        return body

    text = getattr(page, "text", "")
    if callable(text):
        text = text()
    return text if isinstance(text, str) else str(page)


def _listing_address(selector: Any, title_element: Any) -> str:
    address = _first_element_text(selector, ".text-right.mega")
    if address:
        return address

    title_html = getattr(title_element, "html_content", "")
    if title_html:
        parts = re.split(r"<br\s*/?>", title_html, flags=re.IGNORECASE)
        cleaned_parts = [_clean_html(part) for part in parts]
        return ", ".join(part for part in cleaned_parts if part)
    return _clean_text(_element_text(title_element))


def _parse_overview(selector: Any) -> dict[str, Any]:
    overview = {
        "tenure": None,
        "price_text": None,
        "size_text": None,
        "type_labels": [],
    }
    tenure_labels = {
        "freehold",
        "leasehold",
        "share of freehold",
        "long leasehold",
        "to let",
    }

    for item in selector.css(".overview__details li"):
        spans = item.css("span")
        if len(spans) < 2:
            continue

        label = _clean_text(_element_text(spans[0])).rstrip(":").strip()
        value = _clean_text(_element_text(spans[1]))
        if not label or not value:
            continue

        label_lower = label.lower()
        if label_lower in tenure_labels:
            overview["tenure"] = label_lower
            overview["price_text"] = value
        elif label_lower == "tenure":
            overview["tenure"] = value
        elif label_lower == "types":
            overview["type_labels"] = [
                item.strip() for item in value.split(",") if item.strip()
            ]
        elif label_lower == "size":
            overview["size_text"] = value
        elif "price" in label_lower:
            overview["price_text"] = value

    return overview


def _coordinates(selector: Any) -> tuple[float | None, float | None]:
    elements = selector.css(".location[data-lat]")
    if not elements:
        return None, None

    attributes = getattr(elements[0], "attrib", {})
    latitude = _bounded_float(attributes.get("data-lat"), -90, 90)
    longitude = _bounded_float(attributes.get("data-long"), -180, 180)
    if latitude is None or longitude is None:
        return None, None
    return latitude, longitude


def _first_image_url(selector: Any) -> str | None:
    images = selector.css("#gallery img") or selector.css(".hero-details__img img")
    if not images:
        return None
    source = getattr(images[0], "attrib", {}).get("src")
    if not isinstance(source, str) or not source.strip():
        return None
    return urljoin(BASE_URL, source.strip())


def _first_element_text(selector: Any, css_selector: str) -> str:
    elements = selector.css(css_selector)
    return _clean_text(_element_text(elements[0])) if elements else ""


def _paragraph_texts(elements: Any) -> list[str]:
    return [
        text for element in elements if (text := _clean_text(_element_text(element)))
    ]


def _join_paragraphs(elements: Any) -> str:
    return "\n\n".join(_paragraph_texts(elements))


def _element_text(element: Any) -> str:
    text = getattr(element, "text", "")
    if callable(text):
        text = text()
    return text if isinstance(text, str) else ""


def _clean_html(value: str) -> str:
    return _clean_text(re.sub(r"<[^>]+>", " ", html.unescape(value)))


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _bounded_float(value: Any, minimum: float, maximum: float) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if minimum <= number <= maximum else None


def _child_text(parent: Any, name: str) -> str:
    for child in parent:
        if _local_name(child.tag) == name:
            return (child.text or "").strip()
    return ""


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]
