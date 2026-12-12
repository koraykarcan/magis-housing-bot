"""Live network tests against magisrealestate.com (skipped by default).

Run explicitly with: pytest -m live
"""

from __future__ import annotations

import pytest

from magisbot.source import MagisClient


@pytest.mark.live
def test_live_discover_locations() -> None:
    cities = MagisClient().discover_locations()
    assert len(cities) >= 1
    assert all(isinstance(c, str) and c.strip() for c in cities)


@pytest.mark.live
def test_live_fetch_listings_all_locations() -> None:
    listings = MagisClient().fetch_listings(all_locations=True, only_available=True)
    assert isinstance(listings, list)
    for item in listings:
        assert item.title
        assert item.url.startswith("https://magisrealestate.com/for-rent/")
