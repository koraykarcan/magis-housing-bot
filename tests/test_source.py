"""Offline tests for magisbot.source using trimmed live HTML fixtures."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from magisbot.source import (
    Listing,
    MagisClient,
    MagisParseError,
    build_query_params,
    filter_listings,
    is_safe_magis_url,
    parse_listings_page,
    parse_locations_from_html,
    parse_price,
    parse_size,
)

FIXTURES = Path(__file__).parent / "fixtures"
LIVE_HTML = (FIXTURES / "magis_live_trimmed.html").read_text(encoding="utf-8")
EMPTY_HTML = (FIXTURES / "magis_empty.html").read_text(encoding="utf-8")


def test_discover_locations_separates_locations_from_other_groups() -> None:
    cities = parse_locations_from_html(LIVE_HTML)
    assert cities == ["'s-Hertogenbosch", "Amersfoort", "Eindhoven", "Rijswijk", "Tilburg"]
    # Ensure unit types and audiences are never mixed into locations.
    for non_city in ("studio", "2-room apartment", "Students", "Starters"):
        assert non_city not in cities


def test_parse_live_fixture_cards_prices_sizes_and_pagination() -> None:
    result = parse_listings_page(LIVE_HTML, current_page=1)
    assert len(result.listings) == 4
    assert result.has_next_page is True
    assert result.is_empty_result is False

    by_title = {item.title: item for item in result.listings}

    # Card 1: available range price + range size with m<sup>2</sup>
    shared = by_title["The City • Shared Living Hub"]
    assert shared.city == "Tilburg"
    assert "Reitseplein" in shared.address
    assert shared.is_available is True
    assert shared.price_text == "€ 590,95 - € 639,69"
    assert shared.price_min_eur == pytest.approx(590.95)
    assert shared.price_max_eur == pytest.approx(639.69)
    assert shared.size_min_m2 == pytest.approx(11.8)
    assert shared.size_max_m2 == pytest.approx(14.3)
    assert "245,50" in shared.service_costs
    assert shared.url == "https://magisrealestate.com/for-rent/the-city/Shared%20Living%20Hub"

    # Card 2: unavailable single price + single size
    novum = by_title["Novum • studio 334"]
    assert novum.city == "Rijswijk"
    assert novum.is_available is False
    assert novum.price_min_eur == pytest.approx(932.93)
    assert novum.size_min_m2 == pytest.approx(22.60)

    # Card 3: thousands separator € 1.077,00
    wing = by_title["The Wing • apartment 5D"]
    assert wing.city == "Amersfoort"
    assert wing.price_min_eur == pytest.approx(1077.00)
    assert wing.size_min_m2 == pytest.approx(48.65)
    assert wing.is_available is False


def test_parse_real_empty_result_page_succeeds() -> None:
    result = parse_listings_page(EMPTY_HTML, current_page=1)
    assert result.listings == []
    assert result.is_empty_result is True
    assert result.has_next_page is False


def test_zero_cards_without_empty_marker_raises_parse_error() -> None:
    block_page = "<html><body><h1>Just a moment...</h1><p>Checking your browser</p></body></html>"
    with pytest.raises(MagisParseError, match="without a recognized empty-results marker"):
        parse_listings_page(block_page)


def test_positive_reported_count_with_zero_cards_raises_parse_error() -> None:
    broken = """
    <html><body>
      <main wire:id="abc">
        <p class="font-medium">5 available residences</p>
        <div class="changed-markup">No anchor links anymore</div>
      </main>
    </body></html>
    """
    with pytest.raises(MagisParseError, match="reports 5 available residences"):
        parse_listings_page(broken)


def test_parser_does_not_depend_on_tailwind_classes() -> None:
    minimal = """
    <html><body>
      <a href="/for-rent/new-building/unit-42">
        <h3>Sunset Residence</h3>
        <p><b>Utrecht</b>, Kanaalstraat</p>
        <p>28.5 m²</p>
        <p><span>€ 1.150,00</span> per month excl.</p>
      </a>
    </body></html>
    """
    result = parse_listings_page(minimal)
    assert len(result.listings) == 1
    item = result.listings[0]
    assert item.title == "Sunset Residence"
    assert item.city == "Utrecht"
    assert item.price_min_eur == pytest.approx(1150.0)
    assert item.size_min_m2 == pytest.approx(28.5)
    assert item.url == "https://magisrealestate.com/for-rent/new-building/unit-42"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("€ 590,95 - € 639,69", (590.95, 639.69)),
        ("€\xa01.077,00", (1077.0, 1077.0)),
        ("€ 1.200", (1200.0, 1200.0)),
        ("€ 950.50", (950.5, 950.5)),
        ("Price on request", (None, None)),
    ],
)
def test_parse_price_variants(raw: str, expected: tuple[float | None, float | None]) -> None:
    assert parse_price(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("22.60 m²", (22.6, 22.6)),
        ("11.8 - 14.3 m2", (11.8, 14.3)),
        ("30,5 m²", (30.5, 30.5)),
        ("Studio", (None, None)),
    ],
)
def test_parse_size_variants(raw: str, expected: tuple[float | None, float | None]) -> None:
    assert parse_size(raw) == expected


def test_filter_listings_never_silently_drops_unparseable_price_or_size() -> None:
    items = [
        Listing(
            url="https://magisrealestate.com/for-rent/a/1",
            title="Garden Studio",
            price_text="€ 800,00",
            price_min_eur=800.0,
            price_max_eur=800.0,
            size_text="25 m²",
            size_min_m2=25.0,
            size_max_m2=25.0,
        ),
        Listing(
            url="https://magisrealestate.com/for-rent/a/2",
            title="Mystery Price Flat",
            price_text="Price on request",
            price_min_eur=None,
            price_max_eur=None,
            size_text="",
            size_min_m2=None,
            size_max_m2=None,
        ),
        Listing(
            url="https://magisrealestate.com/for-rent/a/3",
            title="Expensive Loft",
            price_text="€ 2.000,00",
            price_min_eur=2000.0,
            price_max_eur=2000.0,
            size_text="15 m²",
            size_min_m2=15.0,
            size_max_m2=15.0,
        ),
    ]

    # Default excluded_keywords is empty, so "Garden Studio" is kept!
    filtered = filter_listings(items, max_price=1000.0, min_size=20.0)
    titles = [x.title for x in filtered]
    assert "Garden Studio" in titles
    assert "Mystery Price Flat" in titles
    assert "Expensive Loft" not in titles

    # Explicit excluded_keywords filters by title case-insensitively.
    filtered_kw = filter_listings(items, excluded_keywords=["GARDEN"])
    assert "Garden Studio" not in [x.title for x in filtered_kw]


def test_build_query_params_multi_city_and_pagination() -> None:
    params = build_query_params(["Tilburg", "Eindhoven"], all_locations=False, page=2)
    assert params == [
        ("locations[0]", "Tilburg"),
        ("locations[1]", "Eindhoven"),
        ("only_available", "true"),
        ("page", "2"),
    ]

    all_params = build_query_params(["Tilburg"], all_locations=True, page=1)
    assert all_params == [("only_available", "true")]


def test_fetch_listings_handles_pagination_and_cap() -> None:
    page1 = """
    <html><body>
      <a href="/for-rent/b/1"><h5>Unit 1</h5><p>€ 700,00</p></a>
      <nav aria-label="Pagination Navigation">
        <button wire:click="nextPage('page')">Next</button>
      </nav>
    </body></html>
    """
    page2 = """
    <html><body>
      <a href="/for-rent/b/2"><h5>Unit 2</h5><p>€ 750,00</p></a>
      <nav aria-label="Pagination Navigation">
        <button wire:click="nextPage('page')">Next</button>
      </nav>
    </body></html>
    """
    page3 = """
    <html><body>
      <a href="/for-rent/b/3"><h5>Unit 3</h5><p>€ 800,00</p></a>
    </body></html>
    """

    class FakeResp:
        def __init__(self, body: str) -> None:
            self.content = body.encode("utf-8")
            self.status_code = 200

        def raise_for_status(self) -> None:
            return None

    session = mock.MagicMock()
    session.get.side_effect = [FakeResp(page1), FakeResp(page2), FakeResp(page3)]

    client = MagisClient(session=session, max_pages=2)
    items = client.fetch_listings(locations=["Tilburg", "Eindhoven"])
    assert [i.title for i in items] == ["Unit 1", "Unit 2"]
    assert session.get.call_count == 2
    # Verify TLS verify=True and timeout are always passed.
    for call in session.get.call_args_list:
        assert call.kwargs["verify"] is True
        assert call.kwargs["timeout"] > 0


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://magisrealestate.com/for-rent/the-city/unit-1", True),
        ("https://www.magisrealestate.com/for-rent/x", True),
        ("http://magisrealestate.com/for-rent/x", True),
        ("https://evil.example/for-rent/x", False),
        ("https://magisrealestate.com.evil.example/for-rent/x", False),
        ("javascript:alert(1)", False),
        ("https://user:pass@magisrealestate.com/for-rent/x", False),
        ("https://magisrealestate.com/for-rent/a b", False),
    ],
)
def test_is_safe_magis_url(url: str, expected: bool) -> None:
    assert is_safe_magis_url(url) is expected
