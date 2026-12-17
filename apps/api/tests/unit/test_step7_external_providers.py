"""Step 7 tests: external MCP providers (fake labelling + live via MockTransport).

No live network: every live call goes through ``httpx.MockTransport`` and
``fetch_page`` gets an injected DNS resolver, so DNS is never touched either.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import _bootstrap  # noqa: F401
import httpx
import pytest

from alba_one.mcp_servers import external_providers as ep

FAKE_ENV = {"APP_ENV": "test", "MCP_EXTERNAL_MODE": "fake"}
LIVE_ENV = {"APP_ENV": "test", "MCP_EXTERNAL_MODE": "live"}


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    ep.clear_external_cache()
    yield
    ep.clear_external_cache()


def _transport(handler: Any) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _public_dns(_hostname: str) -> list[str]:
    return ["93.184.216.34"]


def _assert_provenance(result: dict[str, Any], *, provider: str, mode: str) -> None:
    assert result["provider"] == provider
    assert result["mode"] == mode
    assert result["external"] is True
    assert result["is_synthetic"] is (mode == "fake")
    prov = result["provenance"]
    assert prov["provider"] == provider
    assert prov["mode"] == mode
    assert prov["external"] is True
    assert prov["is_synthetic"] is (mode == "fake")
    assert prov["source_url"]
    assert prov["retrieved_at"]


# ---------------------------------------------------------------------------
# Fake mode: labelling, derivation, production refusal
# ---------------------------------------------------------------------------


def test_fake_results_are_labelled_synthetic_and_derived_from_query() -> None:
    web = ep.search_web("cold chain reefer capacity", env=FAKE_ENV)
    _assert_provenance(web, provider="fake", mode="fake")
    assert web["results"]
    for item in web["results"]:
        assert item["provider"] == "fake"
        assert item["is_synthetic"] is True
        assert "[SYNTHETIC]" in item["title"]
        assert "cold chain reefer capacity" in item["snippet"]
        assert item["source_url"].startswith("https://example.invalid/")
        assert item["provenance"]["mode"] == "fake"

    for result, key in [
        (ep.search_news("port news", env=FAKE_ENV), "articles"),
        (ep.track_competitor_releases("rival suite", env=FAKE_ENV), "findings"),
        (ep.lookup_public_benchmarks("JMMLU", env=FAKE_ENV), "benchmarks"),
        (ep.search_papers("corrective RAG", env=FAKE_ENV), "papers"),
        (ep.list_repo_releases("acme/widgets", env=FAKE_ENV), "releases"),
    ]:
        _assert_provenance(result, provider="fake", mode="fake")
        assert result[key], key
        assert all(item["is_synthetic"] is True for item in result[key])
        assert all(item["provider"] == "fake" for item in result[key])

    market = ep.get_market_indices("USDJPY", env=FAKE_ENV)
    _assert_provenance(market, provider="fake", mode="fake")
    assert isinstance(market["value"], float)
    assert "[SYNTHETIC]" in market["summary"]
    # Deterministic derivation from the code, not a canned real quote.
    assert ep.get_market_indices("USDJPY", env=FAKE_ENV)["value"] == market["value"]

    weather = ep.get_port_weather("YOK", env=FAKE_ENV)
    _assert_provenance(weather, provider="fake", mode="fake")
    assert weather["port_code"] == "YOK"
    assert "[SYNTHETIC]" in weather["advisory"]

    regulation = ep.lookup_jp_regulation("労働基準法", env=FAKE_ENV)
    _assert_provenance(regulation, provider="fake", mode="fake")
    assert "[SYNTHETIC]" in regulation["regulation_title"]

    page = ep.fetch_page("https://example.com/page", env=FAKE_ENV)
    _assert_provenance(page, provider="fake", mode="fake")
    assert "[SYNTHETIC]" in page["text"]
    assert "https://example.com/page" in page["text"]


@pytest.mark.parametrize("app_env", ["staging", "production"])
def test_fake_mode_forbidden_in_staging_and_production(app_env: str) -> None:
    env = {"APP_ENV": app_env, "MCP_EXTERNAL_MODE": "fake"}
    with pytest.raises(RuntimeError, match="external_fake_forbidden"):
        ep.search_web("anything", env=env)
    with pytest.raises(RuntimeError, match="external_fake_forbidden"):
        ep.get_port_weather("TYO", env=env)
    # Unset mode defaults to fake, so it is refused there too.
    with pytest.raises(RuntimeError, match="external_fake_forbidden"):
        ep.search_papers("anything", env={"APP_ENV": app_env})


def test_invalid_mode_and_inputs_raise_coded_value_errors() -> None:
    with pytest.raises(ValueError, match="external_config_error"):
        ep.search_web("x", env={"APP_ENV": "test", "MCP_EXTERNAL_MODE": "bogus"})
    with pytest.raises(ValueError, match="external_invalid_input"):
        ep.search_web("  ", env=FAKE_ENV)
    with pytest.raises(ValueError, match="external_invalid_input"):
        ep.list_repo_releases("not-a-repo", env=FAKE_ENV)
    with pytest.raises(ValueError, match="external_unknown_port_code"):
        ep.get_port_weather("XXX", env=FAKE_ENV)


# ---------------------------------------------------------------------------
# SSRF guard on fetch_page (both modes)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/admin",
        "http://127.0.0.1/admin",
        "https://10.0.0.5/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "https://service.internal/page",
    ],
)
def test_fetch_page_ssrf_blocked_in_fake_mode(url: str) -> None:
    with pytest.raises(ValueError, match="external_ssrf_blocked"):
        ep.fetch_page(url, env=FAKE_ENV)


def test_fetch_page_ssrf_blocked_live_without_http_call() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, text="should not happen")

    with pytest.raises(ValueError, match="external_ssrf_blocked"):
        ep.fetch_page("http://127.0.0.1/admin", env=LIVE_ENV, transport=_transport(handler))
    assert calls == []


def test_fetch_page_live_redirect_to_private_ip_blocked() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})

    with pytest.raises(ValueError, match="external_ssrf_blocked"):
        ep.fetch_page(
            "https://example.com/start",
            env=LIVE_ENV,
            transport=_transport(handler),
            dns_resolver=_public_dns,
        )


def test_fetch_page_live_extracts_text_with_provenance() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "example.com"
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text="<html><body><h1>Port notice</h1><script>evil()</script>"
            "<p>Reefer capacity expanded.</p></body></html>",
        )

    page = ep.fetch_page(
        "https://example.com/notice",
        env=LIVE_ENV,
        transport=_transport(handler),
        dns_resolver=_public_dns,
    )
    _assert_provenance(page, provider="httpx_fetcher", mode="live")
    assert page["source_url"] == "https://example.com/notice"
    assert "Port notice" in page["text"]
    assert "Reefer capacity expanded." in page["text"]
    assert "evil" not in page["text"]
    assert page["guardrail_events"] == []


# ---------------------------------------------------------------------------
# Live web search / news / competitor / benchmarks
# ---------------------------------------------------------------------------


def _tavily_handler(seen: dict[str, Any]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Reefer capacity report",
                        "content": "Public report on reefer plugs.",
                        "url": "https://example.com/reefer",
                        "published_date": "2026-12-01",
                    }
                ]
            },
        )

    return handler


def test_search_web_live_tavily() -> None:
    seen: dict[str, Any] = {}
    env = {**LIVE_ENV, "WEB_SEARCH_PROVIDER": "tavily", "TAVILY_API_KEY": "test-key"}
    result = ep.search_web("reefer capacity", env=env, transport=_transport(_tavily_handler(seen)))
    _assert_provenance(result, provider="tavily", mode="live")
    assert seen["auth"] == "Bearer test-key"
    item = result["results"][0]
    assert item["title"] == "Reefer capacity report"
    assert item["source_url"] == "https://example.com/reefer"
    assert item["is_synthetic"] is False
    assert item["provenance"]["provider"] == "tavily"


def test_search_web_live_missing_key_and_brave() -> None:
    with pytest.raises(RuntimeError, match="external_missing_api_key: TAVILY_API_KEY"):
        ep.search_web("x", env=LIVE_ENV, transport=_transport(lambda r: httpx.Response(200)))

    def brave_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-subscription-token"] == "test-key"
        return httpx.Response(
            200,
            json={
                "web": {
                    "results": [
                        {
                            "title": "Brave hit",
                            "description": "snippet",
                            "url": "https://example.org/hit",
                        }
                    ]
                }
            },
        )

    env = {**LIVE_ENV, "WEB_SEARCH_PROVIDER": "brave", "BRAVE_API_KEY": "test-key"}
    result = ep.search_web("hit", env=env, transport=_transport(brave_handler))
    _assert_provenance(result, provider="brave", mode="live")
    assert result["results"][0]["source_domain"] == "example.org"


def test_competitor_and_benchmarks_live_map_web_results() -> None:
    env = {**LIVE_ENV, "TAVILY_API_KEY": "test-key"}
    findings = ep.track_competitor_releases(
        "rival suite", env=env, transport=_transport(_tavily_handler({}))
    )
    _assert_provenance(findings, provider="tavily", mode="live")
    assert findings["findings"][0]["competitor"] == "Reefer capacity report"
    assert findings["findings"][0]["summary"]

    benchmarks = ep.lookup_public_benchmarks(
        "JMMLU", env=env, transport=_transport(_tavily_handler({}))
    )
    _assert_provenance(benchmarks, provider="tavily", mode="live")
    bench = benchmarks["benchmarks"][0]
    assert bench["benchmark_name"] == "Reefer capacity report"
    assert bench["score"] is None  # never invented from a snippet
    assert "do not compare directly" in bench["evaluation_caveats"]


def test_search_news_live_gdelt_fallback_and_newsapi_key() -> None:
    def gdelt_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.gdeltproject.org"
        return httpx.Response(
            200,
            json={
                "articles": [
                    {
                        "title": "Port expansion",
                        "url": "https://example.com/news/1",
                        "domain": "example.com",
                        "seendate": "20261217T000000Z",
                    }
                ]
            },
        )

    result = ep.search_news("port", env=LIVE_ENV, transport=_transport(gdelt_handler))
    _assert_provenance(result, provider="gdelt", mode="live")
    assert result["articles"][0]["title"] == "Port expansion"
    assert result["articles"][0]["source_url"] == "https://example.com/news/1"

    def newsapi_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "test-key"
        return httpx.Response(
            200,
            json={
                "articles": [
                    {
                        "title": "NewsAPI story",
                        "description": "desc",
                        "url": "https://example.net/story",
                        "publishedAt": "2026-12-17T00:00:00Z",
                        "source": {"name": "Example News"},
                    }
                ]
            },
        )

    env = {**LIVE_ENV, "NEWS_API_KEY": "test-key"}
    result = ep.search_news("port", env=env, transport=_transport(newsapi_handler))
    _assert_provenance(result, provider="newsapi", mode="live")
    assert result["articles"][0]["source_name"] == "Example News"


# ---------------------------------------------------------------------------
# Live papers / GitHub / market / weather / regulation
# ---------------------------------------------------------------------------


def test_search_papers_live_semantic_scholar() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.semanticscholar.org"
        assert request.headers["x-api-key"] == "test-key"
        assert request.url.params["query"] == "corrective RAG"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "title": "Corrective Retrieval Augmented Generation",
                        "abstract": "We propose CRAG.",
                        "url": "https://www.semanticscholar.org/paper/abc",
                        "year": 2024,
                        "authors": [{"name": "Shi-Qi Yan"}],
                        "externalIds": {"ArXiv": "2401.15884"},
                        "publicationDate": "2024-01-29",
                    }
                ]
            },
        )

    env = {**LIVE_ENV, "SEMANTIC_SCHOLAR_API_KEY": "test-key"}
    result = ep.search_papers("corrective RAG", env=env, transport=_transport(handler))
    _assert_provenance(result, provider="semantic_scholar", mode="live")
    paper = result["papers"][0]
    assert paper["title"].startswith("Corrective Retrieval")
    assert paper["authors"] == ["Shi-Qi Yan"]
    assert paper["source_url"].endswith("/paper/abc")
    assert paper["is_synthetic"] is False


def test_list_repo_releases_live_github_and_http_error_envelope() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/acme/widgets/releases"
        assert request.headers["authorization"] == "Bearer test-token"
        return httpx.Response(
            200,
            json=[
                {
                    "tag_name": "v1.2.3",
                    "name": "Widgets 1.2.3",
                    "body": "Bug fixes.",
                    "html_url": "https://github.com/acme/widgets/releases/tag/v1.2.3",
                    "published_at": "2026-12-01T00:00:00Z",
                    "prerelease": False,
                }
            ],
        )

    env = {**LIVE_ENV, "GITHUB_TOKEN": "test-token"}
    result = ep.list_repo_releases("acme/widgets", env=env, transport=_transport(handler))
    _assert_provenance(result, provider="github", mode="live")
    release = result["releases"][0]
    assert release["tag_name"] == "v1.2.3"
    assert release["source_url"].endswith("/tag/v1.2.3")

    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom test-token")

    with pytest.raises(RuntimeError, match="external_http_error: github returned HTTP 500") as exc:
        ep.list_repo_releases(
            "acme/other", env=env, transport=_transport(failing), cache_ttl_seconds=0
        )
    assert "test-token" not in str(exc.value)


def test_get_market_indices_live_frankfurter_twelvedata_and_unsupported() -> None:
    def frankfurter(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.frankfurter.app"
        assert request.url.params["from"] == "USD"
        return httpx.Response(200, json={"rates": {"JPY": 151.45}})

    result = ep.get_market_indices("USDJPY", env=LIVE_ENV, transport=_transport(frankfurter))
    _assert_provenance(result, provider="frankfurter", mode="live")
    assert result["index_code"] == "USDJPY"
    assert result["value"] == 151.45

    def stooq(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "stooq.com"
        return httpx.Response(
            200,
            text="Symbol,Date,Time,Open,High,Low,Close,Volume\n"
            "^NKX,2026-12-17,00:00,39000,39100,38900,39050.5,0\n",
        )

    result = ep.get_market_indices("NIKKEI225", env=LIVE_ENV, transport=_transport(stooq))
    _assert_provenance(result, provider="stooq", mode="live")
    assert result["value"] == 39050.5

    def twelvedata(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "apikey test-key"
        assert request.url.params["symbol"] == "USD/JPY"
        return httpx.Response(200, json={"price": "152.10"})

    env = {**LIVE_ENV, "MARKET_DATA_API_KEY": "test-key"}
    result = ep.get_market_indices("USDJPY", env=env, transport=_transport(twelvedata))
    _assert_provenance(result, provider="twelvedata", mode="live")
    assert result["value"] == 152.10

    with pytest.raises(ValueError, match="external_unsupported_index"):
        ep.get_market_indices("SCFI_FREIGHT_INDEX", env=LIVE_ENV)


def test_get_port_weather_live_open_meteo() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.open-meteo.com"
        assert float(request.url.params["latitude"]) == pytest.approx(35.44)
        return httpx.Response(
            200,
            json={
                "current": {
                    "time": "2026-12-17T14:00",
                    "wind_speed_10m": 8.1,
                    "wind_gusts_10m": 13.8,
                    "weather_code": 2,
                }
            },
        )

    result = ep.get_port_weather("YOK", env=LIVE_ENV, transport=_transport(handler))
    _assert_provenance(result, provider="open_meteo", mode="live")
    assert result["gust_wind_speed_ms"] == 13.8
    assert result["crane_suspension_threshold_ms"] == 15.0
    assert "below 15" in result["advisory"]
    assert result["source_url"] == "https://api.open-meteo.com/v1/forecast"


def test_lookup_jp_regulation_live_egov() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "laws.e-gov.go.jp"
        assert request.url.params["law_title"] == "労働基準法"
        return httpx.Response(
            200,
            json={
                "laws": [
                    {
                        "law_info": {
                            "law_id": "322AC0000000049",
                            "law_num": "昭和二十二年法律第四十九号",
                        },
                        "revision_info": {"law_title": "労働基準法"},
                    }
                ]
            },
        )

    result = ep.lookup_jp_regulation("労働基準法", env=LIVE_ENV, transport=_transport(handler))
    _assert_provenance(result, provider="egov_laws", mode="live")
    assert result["regulation_title"] == "労働基準法"
    assert result["source_url"] == "https://laws.e-gov.go.jp/law/322AC0000000049"
    assert "official text" in result["summary"]

    empty = _transport(lambda r: httpx.Response(200, json={"laws": []}))
    with pytest.raises(RuntimeError, match="external_no_results"):
        ep.lookup_jp_regulation("存在しない法律", env=LIVE_ENV, transport=empty)


# ---------------------------------------------------------------------------
# TTL cache
# ---------------------------------------------------------------------------


def test_ttl_cache_hits_expiry_and_mutation_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(
            200,
            json={"data": [{"title": "Paper", "url": "https://example.com/p", "authors": []}]},
        )

    transport = _transport(handler)
    first = ep.search_papers("cache me", env=LIVE_ENV, transport=transport)
    first["papers"][0]["title"] = "mutated"
    second = ep.search_papers("cache me", env=LIVE_ENV, transport=transport)
    assert calls["count"] == 1
    assert second["papers"][0]["title"] == "Paper"  # deep copy, no poisoning

    # Advance the cache clock past the default 300s TTL -> refetch.
    real_monotonic = ep._monotonic
    monkeypatch.setattr(ep, "_monotonic", lambda: real_monotonic() + 10_000)
    ep.search_papers("cache me", env=LIVE_ENV, transport=transport)
    assert calls["count"] == 2
    monkeypatch.undo()

    ep.clear_external_cache()
    ep.search_papers("cache me", env=LIVE_ENV, transport=transport)
    assert calls["count"] == 3

    # ttl=0 disables caching entirely.
    ep.search_papers("cache me", env=LIVE_ENV, transport=transport, cache_ttl_seconds=0)
    assert calls["count"] == 4


def test_env_names_are_documented_constants() -> None:
    assert set(ep.EXTERNAL_ENV_NAMES) == {
        "MCP_EXTERNAL_MODE",
        "APP_ENV",
        "WEB_SEARCH_PROVIDER",
        "TAVILY_API_KEY",
        "BRAVE_API_KEY",
        "FIRECRAWL_API_KEY",
        "GITHUB_TOKEN",
        "NEWS_API_KEY",
        "MARKET_DATA_API_KEY",
        "SEMANTIC_SCHOLAR_API_KEY",
    }
    # The module file must not embed any credential-looking literal.
    source = Path(ep.__file__).read_text(encoding="utf-8")
    assert "test-key" not in source
    assert "test-token" not in source
