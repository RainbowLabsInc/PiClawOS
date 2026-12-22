"""Troostwijk-Auktions-Monitor: Antwortstruktur, Seiten, Seen-Abgleich, Geo-Cache."""

import logging

import pytest

from piclaw.tools import geo
from piclaw.tools import marketplace as mp


def _auction(n: int, city: str = "Hamburg") -> dict:
    return {
        "displayId": f"A1-{n}",
        "name": f"Auktion {n}",
        "urlSlug": f"auktion-{n}-A1-{n}",
        "biddingStatus": "BIDDING_OPEN",
        "startDate": 1797606000,
        "endDate": 1799744400,
        "lotCount": 5,
        "collectionDays": [{"countryCode": "de", "city": city}],
    }


def _new_page(items: list, total: int) -> dict:
    return {"allAuctionsListing": {"initialPage": {"items": items, "totalCount": total}}}


class _Resp:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self._payload


class _Session:
    """Liefert pageProps je Seite, danach 404 wie die echte Website."""

    def __init__(self, pages):
        self.pages = pages
        self.requested = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        page = int(url.rsplit("page=", 1)[1])
        self.requested.append(page)
        if page > len(self.pages):
            return _Resp(404, None)
        return _Resp(200, {"pageProps": self.pages[page - 1]})


@pytest.fixture(autouse=True)
def _build_id(monkeypatch):
    async def fake(session):
        return "build"

    monkeypatch.setattr(mp, "_tw_get_build_id", fake)


@pytest.mark.asyncio
async def test_reads_current_structure():
    session = _Session([_new_page([_auction(1)], 1)])
    result = await mp._search_troostwijk_auctions(session)
    assert [r["id"] for r in result] == ["A1-1"]
    assert result[0]["url"] == "https://www.troostwijkauctions.com/de/a/auktion-1-A1-1"
    assert result[0]["location"] == "Hamburg, DE"


@pytest.mark.asyncio
@pytest.mark.parametrize("list_data", [{"uuid": _auction(1)}, [_auction(1)]])
async def test_still_reads_old_structure(list_data):
    session = _Session([{"listData": list_data, "totalSize": 1}])
    result = await mp._search_troostwijk_auctions(session)
    assert [r["id"] for r in result] == ["A1-1"]


@pytest.mark.asyncio
async def test_unknown_structure_is_logged(caplog):
    with caplog.at_level(logging.WARNING, logger=mp.log.name):
        assert await mp._search_troostwijk_auctions(_Session([{"foo": 1}])) == []
    assert "unbekannte Antwortstruktur" in caplog.text


@pytest.mark.asyncio
async def test_stops_at_total_without_requesting_missing_page():
    items = [_auction(n) for n in range(78)]
    session = _Session([_new_page(items[:48], 78), _new_page(items[48:], 78)])
    result = await mp._search_troostwijk_auctions(session, max_results=1000)
    assert len(result) == 78
    assert session.requested == [1, 2]


@pytest.mark.asyncio
async def test_monitor_finds_new_auction_behind_known_ones(monkeypatch, tmp_path):
    monkeypatch.setattr(mp, "SEEN_FILE", tmp_path / "seen.json")
    items = [_auction(n) for n in range(40)]

    async def run():
        session = _Session([_new_page(items, len(items))])
        monkeypatch.setattr(mp.aiohttp, "ClientSession", lambda **kw: session)
        return await mp.marketplace_search(
            "", platforms=["troostwijk_auctions"], max_results=24, notify_all=False
        )

    assert (await run())["new_count"] == 40
    assert (await run())["new_count"] == 0
    items.append(_auction(99))
    assert [r["id"] for r in (await run())["new"]] == ["A1-99"]


@pytest.mark.asyncio
async def test_failed_geocoding_is_retried(monkeypatch):
    monkeypatch.setattr(geo, "_GEOCODE_CACHE", {})
    answers = [None, (53.5, 10.0)]
    calls = []

    async def fake(session, params):
        calls.append(params)
        return answers[len(calls) - 1]

    monkeypatch.setattr(geo, "nominatim_query", fake)
    assert await geo.plz_to_coords(None, "20095", "de") is None
    assert await geo.plz_to_coords(None, "20095", "de") == (53.5, 10.0)
    assert await geo.plz_to_coords(None, "20095", "de") == (53.5, 10.0)
    assert len(calls) == 2
