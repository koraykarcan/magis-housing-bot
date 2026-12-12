"""Magis Real Estate HTTP client, live location discovery, and HTML parser."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup, Tag

logger = logging.getLogger("magisbot.source")

BASE_URL = "https://magisrealestate.com"
FOR_RENT_URL = f"{BASE_URL}/for-rent"
ALLOWED_HOSTS = frozenset({"magisrealestate.com", "www.magisrealestate.com"})

DEFAULT_TIMEOUT = 15
DEFAULT_MAX_PAGES = 20
MAX_REDIRECTS = 3

USER_AGENT = (
    "Mozilla/5.0 (compatible; MagisHousingBot/1.0; +https://github.com/koraykarcan/magis-housing-bot)"
)

try:
    import lxml  # noqa: F401

    HTML_PARSER = "lxml"
except ImportError:
    HTML_PARSER = "html.parser"

_EXCLUDED_CHECKBOX_MODELS = frozenset(
    {"unit_types", "target_audiences", "buildings", "only_available"}
)

_UNAVAILABLE_PHRASES = (
    "not available",
    "currently not available",
    "rented",
    "verhuurd",
    "under option",
    "onder optie",
)

_EMPTY_PAGE_PHRASES = (
    "no residences found",
    "no properties found",
    "no listings found",
    "0 available residences",
)

_EURO_AMOUNT_RE = re.compile(r"€\s*([0-9][0-9.,]*)")
_SIZE_RANGE_RE = re.compile(
    r"(?<!\d)(\d{1,6}(?:[.,]\d{1,4})?)\s*(?:[-–—]\s*(\d{1,6}(?:[.,]\d{1,4})?)\s*)?m\s*(?:²|2)\b",
    re.IGNORECASE,
)
_AVAILABLE_COUNT_RE = re.compile(r"\b(\d+)\s+available\s+residences?\b", re.IGNORECASE)
_GOTO_PAGE_RE = re.compile(r"gotoPage\(\s*(\d+)")
_PAGE_QUERY_RE = re.compile(r"[?&]page=(\d+)\b")


class MagisError(RuntimeError):
    """Base error for Magis Real Estate client failures."""


class MagisNetworkError(MagisError):
    """Raised when an HTTP/network request to Magis fails."""


class MagisParseError(MagisError):
    """Raised when the Magis HTML cannot be parsed reliably."""


@dataclass(frozen=True)
class Listing:
    """A single rental listing parsed from magisrealestate.com/for-rent."""

    url: str
    title: str
    city: str = ""
    address: str = ""
    price_text: str = "Price not listed"
    price_min_eur: float | None = None
    price_max_eur: float | None = None
    service_costs: str = ""
    size_text: str = ""
    size_min_m2: float | None = None
    size_max_m2: float | None = None
    is_available: bool = True
    availability_text: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "url": self.url,
            "title": self.title,
            "city": self.city,
            "address": self.address,
            "price_text": self.price_text,
            "price_min_eur": self.price_min_eur,
            "price_max_eur": self.price_max_eur,
            "service_costs": self.service_costs,
            "size_text": self.size_text,
            "size_min_m2": self.size_min_m2,
            "size_max_m2": self.size_max_m2,
            "is_available": self.is_available,
            "availability_text": self.availability_text,
        }


@dataclass(frozen=True)
class PageParseResult:
    """Parsed listings and pagination metadata from one HTML page."""

    listings: list[Listing]
    has_next_page: bool
    reported_available_count: int | None
    is_empty_result: bool


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def is_safe_magis_url(url: str) -> bool:
    """Return True only for http(s) URLs whose host is magisrealestate.com."""
    if not url or "\\" in url or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    # Comparing the whole netloc also rules out user info and unusual ports.
    return parsed.scheme in ("http", "https") and parsed.netloc.lower() in ALLOWED_HOSTS


def _normalize_listing_url(href: str) -> str | None:
    raw = (href or "").strip()
    if not raw:
        return None
    try:
        full = urljoin(BASE_URL, raw)
    except ValueError:
        return None
    if not is_safe_magis_url(full):
        return None
    parsed = urlparse(full)
    # Require a concrete listing path under /for-rent/<slug>
    path = parsed.path.rstrip("/")
    if not path.startswith("/for-rent/") or len(path) <= len("/for-rent/"):
        return None
    # Drop query/fragment for stable canonical IDs while preserving path encoding.
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def _parse_euro_number(raw: str) -> float | None:
    token = raw.strip().rstrip(".,")
    if not token:
        return None
    try:
        if "." in token and "," in token:
            if token.rfind(",") > token.rfind("."):
                # European: 1.077,00
                normalized = token.replace(".", "").replace(",", ".")
            else:
                # US: 1,077.00
                normalized = token.replace(",", "")
        elif "," in token:
            if re.fullmatch(r"\d{1,3}(?:,\d{3})+", token):
                normalized = token.replace(",", "")
            else:
                normalized = token.replace(",", ".")
        elif "." in token:
            if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", token):
                normalized = token.replace(".", "")
            else:
                normalized = token
        else:
            normalized = token
        return float(normalized)
    except ValueError:
        return None


def parse_price(text: str) -> tuple[float | None, float | None]:
    """Parse single or range EUR prices like '€ 1.077,00' or '€ 590,95 - € 639,69'."""
    cleaned = _clean_text(text)
    if not cleaned:
        return None, None
    matches = _EURO_AMOUNT_RE.findall(cleaned)
    values = [v for m in matches if (v := _parse_euro_number(m)) is not None]
    if not values:
        return None, None
    if len(values) == 1:
        return values[0], values[0]
    return min(values[0], values[1]), max(values[0], values[1])


def parse_size(text: str) -> tuple[float | None, float | None]:
    """Parse single or range surface area like '22.60 m²' or '11.8 - 14.3 m2'."""
    cleaned = _clean_text(text)
    if not cleaned:
        return None, None
    match = _SIZE_RANGE_RE.search(cleaned)
    if not match:
        return None, None
    first = _parse_euro_number(match.group(1))
    second = _parse_euro_number(match.group(2)) if match.group(2) else first
    if first is None:
        return None, None
    if second is None:
        return first, first
    return min(first, second), max(first, second)


def _wire_model_value(tag: Tag) -> str | None:
    for attr_name, attr_val in tag.attrs.items():
        if (attr_name == "wire:model" or attr_name.startswith("wire:model.")) and isinstance(
            attr_val, str
        ):
            return attr_val.strip()
    return None


def parse_locations_from_html(html: bytes | str) -> list[str]:
    """Extract city names from the locations checkbox group only."""
    soup = BeautifulSoup(html, HTML_PARSER)
    locations: list[str] = []
    seen: set[str] = set()

    def _collect_from_container(container: Tag) -> None:
        for cb in container.find_all(["ui-checkbox", "input"]):
            if cb.name == "input" and cb.get("type") != "checkbox":
                continue
            val = (cb.get("value") or cb.get("label") or "").strip()
            if val and val not in seen:
                seen.add(val)
                locations.append(val)

    # Primary strategy: explicit Livewire locations group (separates from unit_types,
    # target_audiences, buildings, and only_available).
    for tag in soup.find_all(True):
        if _wire_model_value(tag) == "locations":
            _collect_from_container(tag)

    if locations:
        return locations

    # Fallback strategy: look for a Flux checkbox group whose nearby heading says Location/City,
    # explicitly skipping known non-location groups.
    for grp in soup.find_all(attrs={"data-flux-checkbox-group": True}):
        model = _wire_model_value(grp)
        if model in _EXCLUDED_CHECKBOX_MODELS:
            continue
        heading = grp.find_previous(["h2", "h3", "h4", "h5", "h6", "legend", "label"])
        heading_text = _clean_text(heading.get_text(" ")) if heading else ""
        if any(word in heading_text.lower() for word in ("location", "city", "cities")):
            _collect_from_container(grp)

    if not locations:
        raise MagisParseError(
            "Could not discover any locations from magisrealestate.com/for-rent "
            "(the filter markup may have changed)."
        )
    return locations


def _extract_card_price(anchor: Tag) -> tuple[str, float | None, float | None, str]:
    service_costs = ""
    main_price_text = ""

    for p in anchor.find_all("p"):
        p_text = _clean_text(p.get_text(" ", strip=True))
        if "€" not in p_text:
            continue
        lower = p_text.lower()
        if "service cost" in lower or p_text.startswith("*"):
            if not service_costs:
                service_costs = p_text.lstrip("* ").strip()
            continue
        if not main_price_text:
            # Prefer the highlighted span inside the main price paragraph if present.
            # Avoid `string=...` because Livewire comment nodes make Tag.string None.
            for span in p.find_all("span"):
                span_text = _clean_text(span.get_text(" ", strip=True))
                if "€" in span_text:
                    main_price_text = span_text
                    break
            if not main_price_text:
                main_price_text = p_text

    if not main_price_text:
        for el in anchor.find_all(["span", "div"]):
            txt = _clean_text(el.get_text(" ", strip=True))
            if "€" in txt and "service cost" not in txt.lower() and len(txt) < 60:
                main_price_text = txt
                break

    if not main_price_text:
        return "Price not listed", None, None, service_costs

    p_min, p_max = parse_price(main_price_text)
    return main_price_text, p_min, p_max, service_costs


def _extract_card_size(anchor: Tag) -> tuple[str, float | None, float | None]:
    for p in anchor.find_all("p"):
        # Join without extra spaces so '11.8 - 14.3 m<sup>2</sup>' stays '11.8 - 14.3 m2'.
        raw_joined = _clean_text(p.get_text("", strip=True))
        if not raw_joined:
            continue
        s_min, s_max = parse_size(raw_joined)
        if s_min is not None:
            display = re.sub(r"m\s*2\b", "m²", raw_joined, flags=re.IGNORECASE)
            return display, s_min, s_max
    return "", None, None


def _extract_card_location(anchor: Tag, heading: Tag | None) -> tuple[str, str]:
    loc_p: Tag | None = None
    if heading is not None:
        # Location paragraph normally sits in the same header container after the heading.
        parent_block = heading.parent.parent if heading.parent and heading.parent.parent else anchor
        for p in parent_block.find_all("p", recursive=True):
            if p.find("b") is not None:
                loc_p = p
                break
    if loc_p is None:
        for p in anchor.find_all("p"):
            if p.find("b") is not None and "€" not in p.get_text():
                loc_p = p
                break
    if loc_p is None:
        return "", ""
    bold = loc_p.find("b")
    city = _clean_text(bold.get_text(" ", strip=True)) if bold else ""
    full = _clean_text(loc_p.get_text("", strip=True))
    # Fix spacing after comma like "Tilburg,Reitseplein" -> "Tilburg, Reitseplein"
    full = re.sub(r"\s*,\s*", ", ", full)
    return city, full


def _extract_availability(anchor: Tag) -> tuple[bool, str]:
    container: Tag = anchor
    parent = anchor.parent
    if isinstance(parent, Tag):
        sibling_listing_links = [
            a for a in parent.find_all("a", href=True) if _normalize_listing_url(a.get("href", ""))
        ]
        if len(sibling_listing_links) == 1:
            container = parent

    full_lower = _clean_text(container.get_text(" ", strip=True)).lower()
    for phrase in _UNAVAILABLE_PHRASES:
        if phrase in full_lower:
            return False, "Not available"

    # Extract positive badge if present in sibling overlay.
    if container is not anchor:
        for sibling in container.find_all(["p", "span"], recursive=True):
            if anchor in sibling.parents:
                continue
            txt = _clean_text(sibling.get_text(" ", strip=True))
            if "available" in txt.lower() and len(txt) < 40:
                return True, txt
    return True, "Available"


def _has_next_page(soup: BeautifulSoup, current_page: int) -> bool:
    navs = soup.find_all("nav")
    for nav in navs:
        aria = (nav.get("aria-label") or "").lower()
        nav_text = _clean_text(nav.get_text(" ", strip=True)).lower()
        if "pagination" not in aria and "showing" not in nav_text and "next" not in nav_text:
            continue

        for btn in nav.find_all("button"):
            if btn.has_attr("disabled"):
                continue
            wire_click = str(btn.get("wire:click") or "")
            dusk = str(btn.get("dusk") or "")
            if "nextPage" in wire_click or dusk.startswith("nextPage"):
                return True
            goto_match = _GOTO_PAGE_RE.search(wire_click)
            if goto_match and int(goto_match.group(1)) > current_page:
                return True

        for a in nav.find_all("a", href=True):
            rels = [r.lower() for r in (a.get("rel") or [])]
            if "next" in rels:
                return True
            m = _PAGE_QUERY_RE.search(str(a.get("href") or ""))
            if m and int(m.group(1)) > current_page:
                return True

    return False


def parse_listings_page(html: bytes | str, *, current_page: int = 1) -> PageParseResult:
    """Parse one Magis /for-rent HTML page, verifying empty results vs broken markup."""
    soup = BeautifulSoup(html, HTML_PARSER)
    body_text = _clean_text(soup.get_text(" ", strip=True))
    body_lower = body_text.lower()

    count_match = _AVAILABLE_COUNT_RE.search(body_text)
    reported_count = int(count_match.group(1)) if count_match else None

    looks_like_magis = bool(
        soup.find(attrs={"data-flux-checkbox-group": True})
        or soup.find(attrs={"wire:id": True})
        or soup.find("ui-checkbox")
        or reported_count is not None
    )
    has_empty_marker = (reported_count == 0) or any(
        phrase in body_lower for phrase in _EMPTY_PAGE_PHRASES
    )

    listings: list[Listing] = []
    seen_urls: set[str] = set()

    for anchor in soup.find_all("a", href=True):
        url = _normalize_listing_url(str(anchor.get("href", "")))
        if not url or url in seen_urls:
            continue

        heading = anchor.find(["h5", "h4", "h3", "h2"])
        title = _clean_text(heading.get_text(" ", strip=True)) if heading else ""
        if not title:
            img = anchor.find("img", alt=True)
            title = _clean_text(str(img.get("alt", ""))) if img else ""
        if not title:
            slug = urlparse(url).path.rstrip("/").split("/")[-1]
            title = _clean_text(slug.replace("-", " "))
        if not title:
            continue

        city, address = _extract_card_location(anchor, heading)
        price_text, price_min, price_max, service_costs = _extract_card_price(anchor)
        size_text, size_min, size_max = _extract_card_size(anchor)
        is_available, availability_text = _extract_availability(anchor)

        seen_urls.add(url)
        listings.append(
            Listing(
                url=url,
                title=title,
                city=city,
                address=address,
                price_text=price_text,
                price_min_eur=price_min,
                price_max_eur=price_max,
                service_costs=service_costs,
                size_text=size_text,
                size_min_m2=size_min,
                size_max_m2=size_max,
                is_available=is_available,
                availability_text=availability_text,
            )
        )

    if not listings:
        if reported_count is not None and reported_count > 0:
            raise MagisParseError(
                f"Magis reports {reported_count} available residences, but 0 listing cards were "
                "parsed (site markup may have changed)."
            )
        if not (has_empty_marker and looks_like_magis):
            raise MagisParseError(
                "Received 0 listings without a recognized empty-results marker from Magis "
                "(possible site error, block, or markup change)."
            )

    return PageParseResult(
        listings=listings,
        has_next_page=_has_next_page(soup, current_page) if listings else False,
        reported_available_count=reported_count,
        is_empty_result=(len(listings) == 0 and has_empty_marker),
    )


def build_query_params(
    locations: Sequence[str],
    *,
    all_locations: bool = False,
    only_available: bool = True,
    page: int = 1,
) -> list[tuple[str, str]]:
    """Build query parameters for magisrealestate.com/for-rent."""
    params: list[tuple[str, str]] = []
    if not all_locations:
        cleaned = [loc.strip() for loc in locations if loc.strip()]
        for idx, city in enumerate(cleaned):
            params.append((f"locations[{idx}]", city))
    params.append(("only_available", "true" if only_available else "false"))
    if page > 1:
        params.append(("page", str(page)))
    return params


def filter_listings(
    listings: Sequence[Listing],
    *,
    max_price: float | None = None,
    min_size: float | None = None,
    excluded_keywords: Sequence[str] = (),
    include_unavailable: bool = False,
) -> list[Listing]:
    """Filter parsed listings without silently dropping items whose price or size is unparseable."""
    keywords = [kw.strip().lower() for kw in excluded_keywords if kw.strip()]
    matched: list[Listing] = []
    for item in listings:
        if not include_unavailable and not item.is_available:
            continue
        if (
            max_price is not None
            and item.price_min_eur is not None
            and item.price_min_eur > max_price
        ):
            continue
        if (
            min_size is not None
            and item.size_max_m2 is not None
            and item.size_max_m2 < min_size
        ):
            continue
        if keywords:
            lower_title = item.title.lower()
            if any(kw in lower_title for kw in keywords):
                continue
        matched.append(item)
    return matched


class MagisClient:
    """HTTP client for Magis Real Estate (TLS verification always enabled)."""

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> None:
        self.session = session or requests.Session()
        self.timeout = timeout
        self.max_pages = max(1, int(max_pages))
        self.headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

    def _get(self, url: str, params: list[tuple[str, str]] | None = None) -> requests.Response:
        try:
            for _ in range(MAX_REDIRECTS + 1):
                response = self.session.get(
                    url,
                    params=params,
                    headers=self.headers,
                    timeout=self.timeout,
                    verify=True,
                    allow_redirects=False,
                )
                if response.status_code not in (301, 302, 303, 307, 308):
                    response.raise_for_status()
                    return response
                # Follow redirects only inside the Magis site, and never down to plain http.
                url, params = urljoin(url, response.headers.get("Location", "")), None
                if not url.startswith("https://") or not is_safe_magis_url(url):
                    raise MagisNetworkError("Magis Real Estate redirected to an unexpected address.")
            raise MagisNetworkError("Magis Real Estate redirected too many times.")
        except (requests.exceptions.RequestException, ValueError) as exc:
            raise MagisNetworkError(f"Failed to fetch Magis Real Estate: {exc}") from exc

    def discover_locations(self) -> list[str]:
        """Fetch live city filters currently offered on magisrealestate.com/for-rent."""
        response = self._get(FOR_RENT_URL)
        return parse_locations_from_html(response.content)

    def fetch_listings(
        self,
        *,
        locations: Sequence[str] = (),
        all_locations: bool = False,
        only_available: bool = True,
    ) -> list[Listing]:
        """Fetch all paginated listings matching the requested locations (capped at max_pages)."""
        all_items: list[Listing] = []
        seen_urls: set[str] = set()

        for page in range(1, self.max_pages + 1):
            params = build_query_params(
                locations,
                all_locations=all_locations,
                only_available=only_available,
                page=page,
            )
            response = self._get(FOR_RENT_URL, params=params)
            parsed = parse_listings_page(response.content, current_page=page)

            new_on_page = 0
            for item in parsed.listings:
                if item.url not in seen_urls:
                    seen_urls.add(item.url)
                    all_items.append(item)
                    new_on_page += 1

            if not parsed.has_next_page:
                break
            if page > 1 and new_on_page == 0:
                logger.warning("Pagination page %d returned no new listings; stopping.", page)
                break
            if page == self.max_pages:
                logger.warning(
                    "Reached pagination cap of %d pages (%d listings collected).",
                    self.max_pages,
                    len(all_items),
                )

        return all_items
