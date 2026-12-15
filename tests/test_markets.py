"""Exchange APIs (spec 06, § 2.4-2.5): STON.fi, DeDust, daily cache — no network (MockTransport)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest

FIX = Path(__file__).parent / "fixtures" / "jetton"
USDT_EQ = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"
HONEYPOT_EQ = "EQCQfEu9EfR-j_BM-S_FfyFIN22Nt4airMqtwR1GHNC_P6pQ"
TAXABLE_EQ = "EQDxnpzUaBsI9cvGPjuxRM3rHGTHDp92vGTKxPodiomXdtAa"


def body(name: str) -> bytes:
    return json.dumps(json.loads((FIX / name).read_text(encoding="utf-8"))["response"]).encode()


def client(routes: dict[str, bytes | int], calls: list | None = None) -> httpx.Client:
    """Fake exchange API: path -> body, or path -> HTTP status for a failure."""
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request.url.path)
        for path, answer in routes.items():
            if request.url.path.startswith(path):
                return httpx.Response(answer, text="down") if isinstance(answer, int) else httpx.Response(200, content=answer)
        return httpx.Response(404, text="no route")
    return httpx.Client(transport=httpx.MockTransport(handler))


# --- daily cache -------------------------------------------------------------------


def test_cache_second_call_does_not_fetch(tmp_path):
    from mena_agent.markets import daily_cache
    fetched = []
    fetch = lambda: fetched.append(1) or b"[]"  # noqa: E731
    daily_cache.get("x", fetch, today=date(2026, 11, 19), root=tmp_path)
    daily_cache.get("x", fetch, today=date(2026, 11, 19), root=tmp_path)
    assert fetched == [1]


def test_cache_new_day_fetches_again(tmp_path):
    from mena_agent.markets import daily_cache
    fetched = []
    fetch = lambda: fetched.append(1) or b"[]"  # noqa: E731
    daily_cache.get("x", fetch, today=date(2026, 11, 19), root=tmp_path)
    daily_cache.get("x", fetch, today=date(2026, 11, 20), root=tmp_path)
    assert len(fetched) == 2


def test_cache_failed_download_uses_yesterday_and_says_age(tmp_path):
    from mena_agent.markets import daily_cache
    daily_cache.get("x", lambda: b"\"old\"", today=date(2026, 11, 18), root=tmp_path)

    def down() -> bytes:
        raise httpx.ConnectError("down")
    assert daily_cache.get("x", down, today=date(2026, 11, 19), root=tmp_path) == b"\"old\""
    assert daily_cache.age("x", today=date(2026, 11, 19), root=tmp_path) == 1


# --- STON.fi -----------------------------------------------------------------------


def stonfi_client(calls=None, **overrides):
    routes = {"/v1/assets": body("stonfi_assets_sample.json"), "/v1/swap/simulate": body("stonfi_simulate.json"),
              "/v1/pools/by_market": body("stonfi_pools.json")}
    routes.update(overrides)
    return client(routes, calls)


def test_risk_tags_only_from_the_four(tmp_path):
    from mena_agent.markets import stonfi
    honeypot = stonfi.labels(HONEYPOT_EQ, client=stonfi_client(), cache_root=tmp_path)
    assert set(honeypot["risk"]) == {"asset:fake", "asset:honeypot", "asset:suspicious"}
    usdt = stonfi.labels(USDT_EQ, client=stonfi_client(), cache_root=tmp_path)
    assert usdt["risk"] == [] and "asset:popular" in usdt["tags"]


def test_taxable_flag_is_a_risk_tag(tmp_path):
    from mena_agent.markets import stonfi
    assert "taxable" in stonfi.labels(TAXABLE_EQ, client=stonfi_client(), cache_root=tmp_path)["risk"]


def test_labels_say_source(tmp_path):
    from mena_agent.markets import dedust, stonfi
    assert stonfi.labels(USDT_EQ, client=stonfi_client(), cache_root=tmp_path)["source"] == "STON.fi"
    dd = client({"/v2/assets": body("dedust_assets.json")})
    assert dedust.labels(USDT_EQ, client=dd, cache_root=tmp_path)["source"] == "DeDust"


def test_not_listed_on_stonfi_is_not_an_error(tmp_path):
    from mena_agent.markets import stonfi
    other = "EQA6k4VLi9Xps8Fp_32fop5-kMhJVtp3JoxVnmkerLkucBpL"
    result = stonfi.labels(other, client=stonfi_client(), cache_root=tmp_path)
    assert result["listed"] is False and result["error"] is None and result["tags"] == []


def test_gram_address_is_the_ton_kind_asset(tmp_path):
    from mena_agent.markets import stonfi
    assert stonfi.gram_address(client=stonfi_client(), cache_root=tmp_path) == "EQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAM9c"


def test_pools_map_reserves_to_jetton_and_gram(tmp_path):
    from mena_agent.markets import stonfi
    gram = stonfi.gram_address(client=stonfi_client(), cache_root=tmp_path)
    pools = stonfi.pools(USDT_EQ, gram, client=stonfi_client())
    big = next(p for p in pools if p["address"] == "EQCGScrZe1xbyWqWDvdI6mzP-GAcAWFv6ZXuaJOuSqemxku4")
    assert big["reserve_jetton"] == 2199675800931 and big["reserve_gram"] == 2125632045876038
    assert big["dex"] == "STON.fi" and big["source"] == "STON.fi"
    reversed_pool = next(p for p in pools if p["address"] == "EQCKwzXtkJ-UbcQqzN-VkUAqTf5tuYwr5XWN83X0g__JrDr6")
    assert reversed_pool["reserve_jetton"] == 627040  # token0 is GRAM here


def test_simulate_gives_ask_units(tmp_path):
    from mena_agent.markets import stonfi
    result = stonfi.simulate_sell(USDT_EQ, 1_000_000, "EQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAM9c", client=stonfi_client())
    assert result == {"source": "STON.fi", "units": 1_000_000, "ask_units": 966016213, "error": None}


def test_simulate_zero_is_reported_not_hidden():
    from mena_agent.markets import stonfi
    zero = json.dumps({"ask_units": "0"}).encode()
    result = stonfi.simulate_sell(USDT_EQ, 5, "x", client=stonfi_client(**{"/v1/swap/simulate": zero}))
    assert result["ask_units"] == 0 and result["error"] is None


def test_stonfi_down_gives_error_not_empty_tags(tmp_path):
    from mena_agent.markets import stonfi
    result = stonfi.labels(USDT_EQ, client=stonfi_client(**{"/v1/assets": 503}), cache_root=tmp_path)
    assert result["error"] and result["listed"] is None and result["tags"] == []
    sim = stonfi.simulate_sell(USDT_EQ, 5, "x", client=stonfi_client(**{"/v1/swap/simulate": 503}))
    assert sim["ask_units"] is None and sim["error"]


def test_dedust_unknown_asset_is_none(tmp_path):
    from mena_agent.markets import dedust
    dd = client({"/v2/assets": body("dedust_assets.json")})
    result = dedust.labels(USDT_EQ, client=dd, cache_root=tmp_path)  # DeDust's curated list has no USDT
    assert result["risk_score"] is None and result["listed"] is False
    scale = dedust.labels("EQBlqsm144Dq6SjbPI4jjZvA1hqTIP3CvHovbIfW_t-SCALE", client=dd, cache_root=tmp_path)
    assert scale["risk_score"] == 0.18


def test_dedust_pools_only_jetton_gram_pairs(tmp_path):
    from mena_agent.markets import dedust
    dd = client({"/v2/pools": body("dedust_pools_sample.json")})
    pools = dedust.pools(USDT_EQ, client=dd, cache_root=tmp_path)
    main = next(p for p in pools if p["address"] == "EQA-X_yo3fzzbDbJ_0bzFWKqtRuZFIRa1sJsveZJ1YpViO3r")
    assert main["reserve_gram"] == 224131114239675 and main["reserve_jetton"] == 328325558036
    assert all(p["dex"] == "DeDust" for p in pools)


def test_cache_broken_download_is_not_saved_as_today(tmp_path):
    """Review 2026-11-20: a truncated 200 answer became today's file and broke every question that day."""
    from mena_agent.markets import daily_cache
    daily_cache.get("x", lambda: b'{"ok": 1}', today=date(2026, 11, 18), root=tmp_path)
    assert daily_cache.get("x", lambda: b'{"trunc', today=date(2026, 11, 19), root=tmp_path) == b'{"ok": 1}'
    assert not (tmp_path / "x-2026-11-19.json").exists()


def test_cache_parallel_cold_start_downloads_once(tmp_path):
    """Review 2026-11-20: two threads wrote the same .tmp file and one failed."""
    import threading
    import time as _time
    from mena_agent.markets import daily_cache
    fetched, errors, results = [], [], []

    def fetch() -> bytes:
        fetched.append(1)
        _time.sleep(0.05)
        return b"[1, 2, 3]"

    def worker() -> None:
        try:
            results.append(daily_cache.get("x", fetch, today=date(2026, 11, 19), root=tmp_path))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and results == [b"[1, 2, 3]"] * 4 and len(fetched) == 1
