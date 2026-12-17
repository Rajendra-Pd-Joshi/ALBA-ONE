"""Live/fake external MCP providers (Step 7, ``mcp_servers/external_providers.py``).

Sync ``httpx`` implementations for the ten ``external``-class MCP tools whose
handlers in ``handlers.py`` previously returned canned fixtures:

``search_web``, ``fetch_page``, ``search_news``, ``track_competitor_releases``,
``lookup_public_benchmarks``, ``search_papers``, ``list_repo_releases``,
``get_market_indices``, ``get_port_weather`` and ``lookup_jp_regulation``.

Configuration is read from environment-variable *names* only (values are never
logged, cached in cache keys, or echoed in errors):

- ``MCP_EXTERNAL_MODE``: ``fake`` (default when unset) or ``live``. Fake mode is
  forbidden when ``APP_ENV`` is ``staging`` or ``production`` and every fake
  result is labelled ``provider="fake"`` / ``is_synthetic=True`` with
  ``[SYNTHETIC]`` text derived from the query — never presented as real data.
- ``WEB_SEARCH_PROVIDER``: ``tavily`` (default) | ``brave`` | ``firecrawl``,
  with ``TAVILY_API_KEY`` / ``BRAVE_API_KEY`` / ``FIRECRAWL_API_KEY``.
- Optional keys: ``GITHUB_TOKEN`` (GitHub releases; unauthenticated otherwise),
  ``NEWS_API_KEY`` (NewsAPI; GDELT public API otherwise),
  ``MARKET_DATA_API_KEY`` (Twelve Data; Frankfurter/Stooq public data
  otherwise), ``SEMANTIC_SCHOLAR_API_KEY`` (Semantic Scholar; keyless
  otherwise).

Live mode calls real public/provider HTTP APIs through ``httpx`` with an
injectable ``transport`` (``httpx.MockTransport`` in tests — no test touches
the network), a per-call ``timeout_seconds`` and an in-process TTL cache
(``cache_ttl_seconds``, 0 disables; see :func:`clear_external_cache`).

Every result preserves the existing handler output keys (``results`` /
``articles`` / ``findings`` / ``benchmarks`` / ``papers`` / ``releases`` /
``value`` / weather and regulation fields) and adds ``provider``,
``is_synthetic``, ``mode`` and ``provenance``
``{provider, source_url, retrieved_at, external: True, mode, is_synthetic}``
at the top level and on each list item. ``fetch_page`` reuses the SSRF-hardened
fetcher (scheme/host/DNS/redirect checks; private, loopback, link-local,
metadata and ``localhost`` targets blocked) in both modes.

Failures raise ``ValueError`` (invalid input / SSRF / config) or
``RuntimeError`` (missing key / HTTP / empty upstream) with a stable
``external_<code>:`` message prefix.
"""

from __future__ import annotations

import copy
import csv
import hashlib
import io
import ipaddress
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from alba_one.mcp_servers.web_search.fetcher import (
    fetch_page_safely,
    validate_url_ssrf_and_domain_policy,
)
from alba_one.mcp_servers.web_search.providers.brave import BraveSearchProvider
from alba_one.mcp_servers.web_search.providers.firecrawl import FirecrawlSearchProvider
from alba_one.mcp_servers.web_search.providers.tavily import TavilySearchProvider

__all__ = [
    "EXTERNAL_ENV_NAMES",
    "clear_external_cache",
    "fetch_page",
    "get_market_indices",
    "get_port_weather",
    "list_repo_releases",
    "lookup_jp_regulation",
    "lookup_public_benchmarks",
    "search_news",
    "search_papers",
    "search_web",
    "track_competitor_releases",
]

EXTERNAL_ENV_NAMES: tuple[str, ...] = (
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
)

_PROD_LIKE_ENVS = frozenset({"staging", "production"})
_WEB_PROVIDERS = {
    "tavily": (TavilySearchProvider, "TAVILY_API_KEY", "https://api.tavily.com/search"),
    "brave": (
        BraveSearchProvider,
        "BRAVE_API_KEY",
        "https://api.search.brave.com/res/v1/web/search",
    ),
    "firecrawl": (
        FirecrawlSearchProvider,
        "FIRECRAWL_API_KEY",
        "https://api.firecrawl.dev/v1/search",
    ),
}
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_USER_AGENT = "ALBA-ONE/1.0 (+https://albaconnect.co.jp/)"
_CRANE_SUSPENSION_THRESHOLD_MS = 15.0

# Port code -> (display name, latitude, longitude) for Open-Meteo.
_PORTS: dict[str, tuple[str, float, float]] = {
    "TYO": ("Tokyo", 35.65, 139.77),
    "YOK": ("Yokohama", 35.44, 139.64),
    "NGO": ("Nagoya", 35.08, 136.88),
    "OSA": ("Osaka", 34.65, 135.43),
    "KOB": ("Kobe", 34.68, 135.20),
    "HKT": ("Hakata", 33.60, 130.40),
    "KWS": ("Kawasaki", 35.53, 139.70),
    "CHB": ("Chiba", 35.61, 140.10),
}

# index_code -> (Twelve Data symbol, Stooq symbol or None, Frankfurter pair or None)
_MARKET_SYMBOLS: dict[str, tuple[str, str | None, tuple[str, str] | None]] = {
    "USDJPY": ("USD/JPY", "usdjpy", ("USD", "JPY")),
    "EURJPY": ("EUR/JPY", "eurjpy", ("EUR", "JPY")),
    "EURUSD": ("EUR/USD", "eurusd", ("EUR", "USD")),
    "NIKKEI225": ("N225", "^nkx", None),
    "N225": ("N225", "^nkx", None),
    "SPX": ("SPX", "^spx", None),
    "NASDAQ": ("NDX", "^ndq", None),
    "NDX": ("NDX", "^ndq", None),
    "DJI": ("DJI", "^dji", None),
    "WTI": ("WTI/USD", "cl.f", None),
    "GOLD": ("XAU/USD", "xauusd", None),
}

# ---------------------------------------------------------------------------
# In-process TTL cache (values deep-copied in/out; keys never contain secrets)
# ---------------------------------------------------------------------------

_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_cache_lock = threading.Lock()
_monotonic = time.monotonic  # assignable in tests to exercise TTL expiry


def clear_external_cache() -> None:
    """Drop all cached external-provider results."""
    with _cache_lock:
        _cache.clear()


def _cached(key: str, ttl_seconds: float, producer: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    if ttl_seconds <= 0:
        return producer()
    now = _monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and hit[0] > now:
            return copy.deepcopy(hit[1])
    result = producer()
    with _cache_lock:
        _cache[key] = (_monotonic() + ttl_seconds, copy.deepcopy(result))
    return result


# ---------------------------------------------------------------------------
# Config / provenance / error helpers
# ---------------------------------------------------------------------------


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _mode(env: Mapping[str, str]) -> str:
    mode = (env.get("MCP_EXTERNAL_MODE") or "fake").strip().lower()
    if mode not in ("fake", "live"):
        raise ValueError(
            f"external_config_error: MCP_EXTERNAL_MODE must be 'fake' or 'live', got {mode!r}."
        )
    if mode == "fake" and (env.get("APP_ENV") or "").strip().lower() in _PROD_LIKE_ENVS:
        raise RuntimeError(
            "external_fake_forbidden: MCP_EXTERNAL_MODE=fake is forbidden when "
            "APP_ENV is staging/production; set MCP_EXTERNAL_MODE=live."
        )
    return mode


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _provenance(provider: str, source_url: str, mode: str, retrieved_at: str) -> dict[str, Any]:
    return {
        "provider": provider,
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "external": True,
        "mode": mode,
        "is_synthetic": mode == "fake",
    }


def _envelope(
    base: dict[str, Any], *, provider: str, source_url: str, mode: str, retrieved_at: str
) -> dict[str, Any]:
    base["provider"] = provider
    base["is_synthetic"] = mode == "fake"
    base["mode"] = mode
    base["external"] = True
    base["provenance"] = _provenance(provider, source_url, mode, retrieved_at)
    return base


def _item_provenance(item: dict[str, Any], *, provider: str, mode: str) -> dict[str, Any]:
    item["provider"] = provider
    item["is_synthetic"] = mode == "fake"
    item["external"] = True
    item["provenance"] = _provenance(
        provider,
        str(item.get("source_url") or item.get("url") or ""),
        mode,
        str(item.get("retrieved_at") or _now_iso()),
    )
    return item


def _require_text(value: str, name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"external_invalid_input: {name} must be a non-empty string.")
    return text


def _clamp_max_results(max_results: int) -> int:
    return max(1, min(int(max_results), 20))


def _slug(text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    words = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40]
    return f"{words or 'query'}-{digest}"


def _derived_number(seed: str, low: float, high: float) -> float:
    digest = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16)
    return round(low + (digest % 10_000) / 10_000 * (high - low), 4)


def _fake_source_url(kind: str, seed: str) -> str:
    return f"https://example.invalid/synthetic/{kind}/{_slug(seed)}"


def _synthetic_text(seed: str) -> str:
    return (
        f"[SYNTHETIC] Fake external result derived from {seed!r}; "
        "generated locally in MCP_EXTERNAL_MODE=fake, not real external data."
    )


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _client(transport: httpx.BaseTransport | None, timeout_seconds: float) -> httpx.Client:
    return httpx.Client(
        transport=transport,
        timeout=timeout_seconds,
        follow_redirects=True,
        headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
    )


def _request(
    provider: str,
    method: str,
    url: str,
    *,
    transport: httpx.BaseTransport | None,
    timeout_seconds: float,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    try:
        with _client(transport, timeout_seconds) as client:
            resp = client.request(method, url, params=params, headers=headers)
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"external_http_error: {provider} request failed ({type(exc).__name__})."
        ) from exc
    if resp.status_code >= 400:
        raise RuntimeError(f"external_http_error: {provider} returned HTTP {resp.status_code}.")
    return resp


def _request_json(provider: str, method: str, url: str, **kwargs: Any) -> Any:
    resp = _request(provider, method, url, **kwargs)
    try:
        return resp.json()
    except ValueError as exc:
        raise RuntimeError(
            f"external_invalid_response: {provider} returned non-JSON content."
        ) from exc


def _web_provider_name(env: Mapping[str, str]) -> str:
    name = (env.get("WEB_SEARCH_PROVIDER") or "tavily").strip().lower()
    if name == "fake":
        raise ValueError(
            "external_config_error: WEB_SEARCH_PROVIDER=fake is not a live provider; "
            "set MCP_EXTERNAL_MODE=fake for synthetic results."
        )
    if name not in _WEB_PROVIDERS:
        raise ValueError(
            "external_config_error: WEB_SEARCH_PROVIDER must be one of "
            f"{sorted(_WEB_PROVIDERS)}, got {name!r}."
        )
    return name


def _live_web_results(
    query: str,
    *,
    lang: str,
    max_results: int,
    recency_days: int | None,
    env: Mapping[str, str],
    transport: httpx.BaseTransport | None,
    timeout_seconds: float,
) -> tuple[str, str, list[dict[str, Any]]]:
    """Run the configured Tavily/Brave/Firecrawl provider; return (name, endpoint, items)."""
    name = _web_provider_name(env)
    provider_cls, key_name, endpoint = _WEB_PROVIDERS[name]
    api_key = (env.get(key_name) or "").strip()
    if not api_key:
        raise RuntimeError(
            f"external_missing_api_key: {key_name} is required for "
            f"WEB_SEARCH_PROVIDER={name} in MCP_EXTERNAL_MODE=live."
        )
    client = _client(transport, timeout_seconds)
    try:
        provider = provider_cls(api_key, timeout_seconds=timeout_seconds, http_client=client)
        found = provider.search(
            query, lang=lang, max_results=max_results, recency_days=recency_days
        )
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(
            f"external_http_error: {name} returned HTTP {exc.response.status_code}."
        ) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"external_http_error: {name} request failed ({type(exc).__name__})."
        ) from exc
    except ValueError as exc:  # provider payload failed SearchResult validation
        raise RuntimeError(
            f"external_invalid_response: {name} returned an unusable result payload."
        ) from exc
    finally:
        client.close()
    items: list[dict[str, Any]] = []
    for result in found:
        item = result.model_dump()
        item["source_url"] = item["url"]
        items.append(_item_provenance(item, provider=name, mode="live"))
    return name, endpoint, items


def _fake_items(kind: str, seed: str, max_results: int, retrieved_at: str) -> list[dict[str, Any]]:
    items = []
    for idx in range(1, max_results + 1):
        item_seed = f"{seed} #{idx}"
        items.append(
            _item_provenance(
                {
                    "title": f"[SYNTHETIC] {kind} result {idx} for {seed}",
                    "snippet": _synthetic_text(item_seed),
                    "url": _fake_source_url(kind, item_seed),
                    "source_url": _fake_source_url(kind, item_seed),
                    "source_domain": "example.invalid",
                    "published_at": None,
                    "retrieved_at": retrieved_at,
                },
                provider="fake",
                mode="fake",
            )
        )
    return items


# ---------------------------------------------------------------------------
# search_web / fetch_page
# ---------------------------------------------------------------------------


def search_web(
    query: str,
    *,
    lang: str = "ja",
    max_results: int = 5,
    recency_days: int | None = 30,
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_seconds: float = 10.0,
    cache_ttl_seconds: float = 300.0,
    **_ignored: Any,
) -> dict[str, Any]:
    """Web search via Tavily/Brave/Firecrawl (live) or labelled fake results."""
    query = _require_text(query, "query")
    max_results = _clamp_max_results(max_results)
    environ = _env(env)
    mode = _mode(environ)
    provider_name = "fake" if mode == "fake" else _web_provider_name(environ)

    def produce() -> dict[str, Any]:
        retrieved_at = _now_iso()
        if mode == "fake":
            results = _fake_items("web-search", query, max_results, retrieved_at)
            source_url = _fake_source_url("web-search", query)
        else:
            _, source_url, results = _live_web_results(
                query,
                lang=lang,
                max_results=max_results,
                recency_days=recency_days,
                env=environ,
                transport=transport,
                timeout_seconds=timeout_seconds,
            )
        return _envelope(
            {"query": query, "results": results},
            provider=provider_name,
            source_url=source_url,
            mode=mode,
            retrieved_at=retrieved_at,
        )

    key = f"search_web|{mode}|{provider_name}|{lang}|{max_results}|{recency_days}|{query}"
    return _cached(key, cache_ttl_seconds, produce)


def _validate_fetch_url(url: str, dns_resolver: Callable[[str], list[str]] | None) -> str:
    """SSRF-validate ``url``; without a resolver, never touch DNS (fake mode/tests)."""
    if dns_resolver is not None:
        resolver = dns_resolver
    else:

        def resolver(hostname: str) -> list[str]:
            try:
                ipaddress.ip_address(hostname)
                return [hostname]  # literal IPs are judged as-is
            except ValueError:
                return ["93.184.216.34"]  # public placeholder; no DNS in fake mode

    try:
        return validate_url_ssrf_and_domain_policy(url, dns_resolver=resolver)
    except PermissionError as exc:
        raise ValueError(f"external_ssrf_blocked: {exc}") from exc


def fetch_page(
    url: str,
    *,
    lang: str = "ja",
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_seconds: float = 10.0,
    cache_ttl_seconds: float = 300.0,
    dns_resolver: Callable[[str], list[str]] | None = None,
    **_ignored: Any,
) -> dict[str, Any]:
    """Fetch a public page through the SSRF-hardened fetcher (live) or fake text.

    The SSRF guard (http/https only; private/loopback/link-local/metadata IPs,
    ``localhost`` and ``.local``/``.internal`` hosts blocked; every redirect hop
    re-validated in live mode) applies in both modes.
    """
    url = _require_text(url, "url")
    environ = _env(env)
    mode = _mode(environ)
    if mode == "fake" or dns_resolver is not None:
        _validate_fetch_url(url, dns_resolver)
    else:
        # Live with real DNS: reject obviously-forbidden hosts before resolving.
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or not host:
            raise ValueError(
                f"external_ssrf_blocked: only http/https URLs with a host are allowed, got {url!r}."
            )
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if (
            host in ("localhost", "0.0.0.0")
            or host.endswith((".local", ".internal"))
            or (ip is not None and not ip.is_global)
        ):
            raise ValueError(f"external_ssrf_blocked: forbidden host {host!r}.")

    def produce() -> dict[str, Any]:
        retrieved_at = _now_iso()
        if mode == "fake":
            base: dict[str, Any] = {
                "source_url": url,
                "retrieved_at": retrieved_at,
                "text": _synthetic_text(url),
                "guardrail_events": [],
            }
            return _envelope(
                base, provider="fake", source_url=url, mode=mode, retrieved_at=retrieved_at
            )
        client = httpx.Client(
            transport=transport,
            timeout=timeout_seconds,
            follow_redirects=False,
            headers={"User-Agent": _USER_AGENT},
        )
        try:
            if dns_resolver is not None:
                fetched = fetch_page_safely(
                    url,
                    lang=lang,
                    timeout_seconds=timeout_seconds,
                    http_client=client,
                    dns_resolver=dns_resolver,
                )
            else:
                fetched = fetch_page_safely(
                    url, lang=lang, timeout_seconds=timeout_seconds, http_client=client
                )
        except PermissionError as exc:
            raise ValueError(f"external_ssrf_blocked: {exc}") from exc
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(
                f"external_http_error: fetch_page returned HTTP {exc.response.status_code}."
            ) from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"external_http_error: fetch_page request failed ({type(exc).__name__})."
            ) from exc
        except ValueError as exc:
            raise ValueError(f"external_invalid_response: {exc}") from exc
        finally:
            client.close()
        return _envelope(
            fetched,
            provider="httpx_fetcher",
            source_url=str(fetched["source_url"]),
            mode=mode,
            retrieved_at=str(fetched["retrieved_at"]),
        )

    return _cached(f"fetch_page|{mode}|{lang}|{url}", cache_ttl_seconds, produce)


# ---------------------------------------------------------------------------
# search_news / competitor intel / benchmarks (web-derived)
# ---------------------------------------------------------------------------


def search_news(
    query: str,
    *,
    lang: str = "ja",
    max_results: int = 5,
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_seconds: float = 10.0,
    cache_ttl_seconds: float = 300.0,
    **_ignored: Any,
) -> dict[str, Any]:
    """News search: NewsAPI when ``NEWS_API_KEY`` is set, else GDELT public API."""
    query = _require_text(query, "query")
    max_results = _clamp_max_results(max_results)
    environ = _env(env)
    mode = _mode(environ)
    news_key = (environ.get("NEWS_API_KEY") or "").strip()
    provider_name = "fake" if mode == "fake" else ("newsapi" if news_key else "gdelt")

    def produce() -> dict[str, Any]:
        retrieved_at = _now_iso()
        if mode == "fake":
            articles = [
                _item_provenance(
                    {
                        "title": item["title"],
                        "summary": item["snippet"],
                        "source_url": item["source_url"],
                        "published_at": None,
                        "retrieved_at": retrieved_at,
                    },
                    provider="fake",
                    mode="fake",
                )
                for item in _fake_items("news", query, max_results, retrieved_at)
            ]
            source_url = _fake_source_url("news", query)
        elif news_key:
            source_url = "https://newsapi.org/v2/everything"
            data = _request_json(
                "newsapi",
                "GET",
                source_url,
                transport=transport,
                timeout_seconds=timeout_seconds,
                params={
                    "q": query,
                    "language": "jp" if lang == "ja" else "en",
                    "pageSize": max_results,
                    "sortBy": "publishedAt",
                },
                headers={"X-Api-Key": news_key},
            )
            raw_articles = data.get("articles") if isinstance(data, dict) else None
            if not isinstance(raw_articles, list):
                raise RuntimeError("external_invalid_response: newsapi returned no articles list.")
            articles = [
                _item_provenance(
                    {
                        "title": str(a.get("title") or a.get("url") or ""),
                        "summary": str(a.get("description") or ""),
                        "source_name": str((a.get("source") or {}).get("name") or ""),
                        "source_url": str(a.get("url") or ""),
                        "published_at": a.get("publishedAt"),
                        "retrieved_at": retrieved_at,
                    },
                    provider="newsapi",
                    mode="live",
                )
                for a in raw_articles[:max_results]
                if isinstance(a, dict)
            ]
        else:
            source_url = "https://api.gdeltproject.org/api/v2/doc/doc"
            data = _request_json(
                "gdelt",
                "GET",
                source_url,
                transport=transport,
                timeout_seconds=timeout_seconds,
                params={
                    "query": query,
                    "mode": "ArtList",
                    "format": "json",
                    "maxrecords": max_results,
                    "sort": "datedesc",
                },
            )
            raw_articles = data.get("articles") if isinstance(data, dict) else None
            if not isinstance(raw_articles, list):
                raise RuntimeError("external_invalid_response: gdelt returned no articles list.")
            articles = [
                _item_provenance(
                    {
                        "title": str(a.get("title") or a.get("url") or ""),
                        "summary": "",
                        "source_name": str(a.get("domain") or ""),
                        "source_url": str(a.get("url") or ""),
                        "published_at": a.get("seendate"),
                        "retrieved_at": retrieved_at,
                    },
                    provider="gdelt",
                    mode="live",
                )
                for a in raw_articles[:max_results]
                if isinstance(a, dict)
            ]
        return _envelope(
            {"query": query, "articles": articles},
            provider=provider_name,
            source_url=source_url,
            mode=mode,
            retrieved_at=retrieved_at,
        )

    key = f"search_news|{mode}|{provider_name}|{lang}|{max_results}|{query}"
    return _cached(key, cache_ttl_seconds, produce)


def track_competitor_releases(
    query: str,
    *,
    lang: str = "ja",
    max_results: int = 5,
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_seconds: float = 10.0,
    cache_ttl_seconds: float = 300.0,
    **_ignored: Any,
) -> dict[str, Any]:
    """Competitor release tracking via the configured web-search provider (live)."""
    query = _require_text(query, "query")
    max_results = _clamp_max_results(max_results)
    environ = _env(env)
    mode = _mode(environ)
    provider_name = "fake" if mode == "fake" else _web_provider_name(environ)

    def produce() -> dict[str, Any]:
        retrieved_at = _now_iso()
        if mode == "fake":
            findings = [
                _item_provenance(
                    {
                        "competitor": item["title"],
                        "summary": item["snippet"],
                        "source_url": item["source_url"],
                        "retrieved_at": retrieved_at,
                    },
                    provider="fake",
                    mode="fake",
                )
                for item in _fake_items("competitor-releases", query, max_results, retrieved_at)
            ]
            source_url = _fake_source_url("competitor-releases", query)
        else:
            _, source_url, results = _live_web_results(
                f"{query} release notes",
                lang=lang,
                max_results=max_results,
                recency_days=90,
                env=environ,
                transport=transport,
                timeout_seconds=timeout_seconds,
            )
            findings = [
                _item_provenance(
                    {
                        "competitor": item["title"],
                        "summary": item["snippet"],
                        "source_url": item["source_url"],
                        "published_at": item.get("published_at"),
                        "retrieved_at": item["retrieved_at"],
                    },
                    provider=provider_name,
                    mode="live",
                )
                for item in results
            ]
        return _envelope(
            {"query": query, "findings": findings},
            provider=provider_name,
            source_url=source_url,
            mode=mode,
            retrieved_at=retrieved_at,
        )

    key = f"track_competitor_releases|{mode}|{provider_name}|{lang}|{max_results}|{query}"
    return _cached(key, cache_ttl_seconds, produce)


def lookup_public_benchmarks(
    query: str,
    *,
    lang: str = "ja",
    max_results: int = 5,
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_seconds: float = 10.0,
    cache_ttl_seconds: float = 300.0,
    **_ignored: Any,
) -> dict[str, Any]:
    """Public benchmark lookup via web search; scores are never invented.

    ``score`` stays ``None`` in live mode because a search snippet is not a
    verified leaderboard value — follow ``source_url`` for the actual number.
    """
    query = _require_text(query, "query")
    max_results = _clamp_max_results(max_results)
    environ = _env(env)
    mode = _mode(environ)
    provider_name = "fake" if mode == "fake" else _web_provider_name(environ)
    caveats = (
        "WARNING: Public leaderboard figures use their own prompts/setup without tenant "
        "ontology or retrieval grounding; do not compare directly to internal ALBA scores. "
        "Verify the value at source_url before citing it."
    )

    def produce() -> dict[str, Any]:
        retrieved_at = _now_iso()
        if mode == "fake":
            benchmarks = [
                _item_provenance(
                    {
                        "benchmark_name": item["title"],
                        "score": None,
                        "evaluation_caveats": f"[SYNTHETIC] {caveats}",
                        "summary": item["snippet"],
                        "source_url": item["source_url"],
                        "retrieved_at": retrieved_at,
                    },
                    provider="fake",
                    mode="fake",
                )
                for item in _fake_items("benchmarks", query, max_results, retrieved_at)
            ]
            source_url = _fake_source_url("benchmarks", query)
        else:
            _, source_url, results = _live_web_results(
                f"{query} public benchmark leaderboard",
                lang=lang,
                max_results=max_results,
                recency_days=None,
                env=environ,
                transport=transport,
                timeout_seconds=timeout_seconds,
            )
            benchmarks = [
                _item_provenance(
                    {
                        "benchmark_name": item["title"],
                        "score": None,
                        "evaluation_caveats": caveats,
                        "summary": item["snippet"],
                        "source_url": item["source_url"],
                        "published_at": item.get("published_at"),
                        "retrieved_at": item["retrieved_at"],
                    },
                    provider=provider_name,
                    mode="live",
                )
                for item in results
            ]
        return _envelope(
            {"query": query, "benchmarks": benchmarks},
            provider=provider_name,
            source_url=source_url,
            mode=mode,
            retrieved_at=retrieved_at,
        )

    key = f"lookup_public_benchmarks|{mode}|{provider_name}|{lang}|{max_results}|{query}"
    return _cached(key, cache_ttl_seconds, produce)


# ---------------------------------------------------------------------------
# search_papers / list_repo_releases
# ---------------------------------------------------------------------------


def search_papers(
    query: str,
    *,
    lang: str = "ja",
    max_results: int = 5,
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_seconds: float = 10.0,
    cache_ttl_seconds: float = 300.0,
    **_ignored: Any,
) -> dict[str, Any]:
    """Paper search via the Semantic Scholar Graph API (key optional)."""
    query = _require_text(query, "query")
    max_results = _clamp_max_results(max_results)
    environ = _env(env)
    mode = _mode(environ)

    def produce() -> dict[str, Any]:
        retrieved_at = _now_iso()
        if mode == "fake":
            papers = [
                _item_provenance(
                    {
                        "title": item["title"],
                        "abstract": item["snippet"],
                        "authors": [],
                        "year": None,
                        "source_url": item["source_url"],
                        "retrieved_at": retrieved_at,
                    },
                    provider="fake",
                    mode="fake",
                )
                for item in _fake_items("papers", query, max_results, retrieved_at)
            ]
            return _envelope(
                {"query": query, "papers": papers},
                provider="fake",
                source_url=_fake_source_url("papers", query),
                mode=mode,
                retrieved_at=retrieved_at,
            )
        source_url = "https://api.semanticscholar.org/graph/v1/paper/search"
        headers: dict[str, str] = {}
        api_key = (environ.get("SEMANTIC_SCHOLAR_API_KEY") or "").strip()
        if api_key:
            headers["x-api-key"] = api_key
        data = _request_json(
            "semantic_scholar",
            "GET",
            source_url,
            transport=transport,
            timeout_seconds=timeout_seconds,
            params={
                "query": query,
                "limit": max_results,
                "fields": "title,abstract,url,year,authors,externalIds,publicationDate",
            },
            headers=headers or None,
        )
        raw_papers = data.get("data") if isinstance(data, dict) else None
        if not isinstance(raw_papers, list):
            raise RuntimeError("external_invalid_response: semantic_scholar returned no data list.")
        papers = []
        for paper in raw_papers[:max_results]:
            if not isinstance(paper, dict):
                continue
            external_ids = paper.get("externalIds") or {}
            paper_url = str(paper.get("url") or "")
            if not paper_url and external_ids.get("ArXiv"):
                paper_url = f"https://arxiv.org/abs/{external_ids['ArXiv']}"
            elif not paper_url and external_ids.get("DOI"):
                paper_url = f"https://doi.org/{external_ids['DOI']}"
            papers.append(
                _item_provenance(
                    {
                        "title": str(paper.get("title") or paper_url),
                        "abstract": str(paper.get("abstract") or ""),
                        "authors": [
                            str(a.get("name"))
                            for a in paper.get("authors") or []
                            if isinstance(a, dict) and a.get("name")
                        ],
                        "year": paper.get("year"),
                        "published_at": paper.get("publicationDate"),
                        "source_url": paper_url,
                        "retrieved_at": retrieved_at,
                    },
                    provider="semantic_scholar",
                    mode="live",
                )
            )
        return _envelope(
            {"query": query, "papers": papers},
            provider="semantic_scholar",
            source_url=source_url,
            mode=mode,
            retrieved_at=retrieved_at,
        )

    key = f"search_papers|{mode}|{lang}|{max_results}|{query}"
    return _cached(key, cache_ttl_seconds, produce)


def list_repo_releases(
    repo: str,
    *,
    lang: str = "ja",
    max_results: int = 5,
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_seconds: float = 10.0,
    cache_ttl_seconds: float = 300.0,
    **_ignored: Any,
) -> dict[str, Any]:
    """GitHub releases via the REST API (``GITHUB_TOKEN`` optional)."""
    repo = _require_text(repo, "repo")
    if not _REPO_RE.match(repo) or ".." in repo:
        raise ValueError(f"external_invalid_input: repo must be 'owner/name', got {repo!r}.")
    max_results = _clamp_max_results(max_results)
    environ = _env(env)
    mode = _mode(environ)

    def produce() -> dict[str, Any]:
        retrieved_at = _now_iso()
        if mode == "fake":
            releases = [
                _item_provenance(
                    {
                        "tag_name": f"v0.0.{idx}-synthetic",
                        "name": f"[SYNTHETIC] {repo} release {idx}",
                        "summary": _synthetic_text(f"{repo} release {idx}"),
                        "published_at": None,
                        "prerelease": False,
                        "source_url": _fake_source_url("github-releases", f"{repo}#{idx}"),
                        "retrieved_at": retrieved_at,
                    },
                    provider="fake",
                    mode="fake",
                )
                for idx in range(1, max_results + 1)
            ]
            return _envelope(
                {"repo": repo, "releases": releases},
                provider="fake",
                source_url=_fake_source_url("github-releases", repo),
                mode=mode,
                retrieved_at=retrieved_at,
            )
        owner, name = repo.split("/", 1)
        source_url = (
            f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(name, safe='')}/releases"
        )
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        token = (environ.get("GITHUB_TOKEN") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = _request_json(
            "github",
            "GET",
            source_url,
            transport=transport,
            timeout_seconds=timeout_seconds,
            params={"per_page": max_results},
            headers=headers,
        )
        if not isinstance(data, list):
            raise RuntimeError("external_invalid_response: github returned no releases list.")
        releases = [
            _item_provenance(
                {
                    "tag_name": str(r.get("tag_name") or ""),
                    "name": str(r.get("name") or r.get("tag_name") or ""),
                    "summary": str(r.get("body") or "")[:1000],
                    "published_at": r.get("published_at"),
                    "prerelease": bool(r.get("prerelease")),
                    "source_url": str(r.get("html_url") or ""),
                    "retrieved_at": retrieved_at,
                },
                provider="github",
                mode="live",
            )
            for r in data[:max_results]
            if isinstance(r, dict)
        ]
        return _envelope(
            {"repo": repo, "releases": releases},
            provider="github",
            source_url=source_url,
            mode=mode,
            retrieved_at=retrieved_at,
        )

    return _cached(
        f"list_repo_releases|{mode}|{lang}|{max_results}|{repo}", cache_ttl_seconds, produce
    )


# ---------------------------------------------------------------------------
# get_market_indices / get_port_weather / lookup_jp_regulation
# ---------------------------------------------------------------------------


def get_market_indices(
    index_code: str,
    *,
    lang: str = "ja",
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_seconds: float = 10.0,
    cache_ttl_seconds: float = 300.0,
    **_ignored: Any,
) -> dict[str, Any]:
    """Market index/FX value.

    Live: Twelve Data when ``MARKET_DATA_API_KEY`` is set; otherwise the
    keyless Frankfurter API for FX pairs and Stooq public quotes for indices.
    Codes with no free public source (e.g. ``SCFI_FREIGHT_INDEX``,
    ``VLSFO_BUNKER_TON_USD``) raise ``external_unsupported_index`` in live
    mode instead of returning an invented number.
    """
    index_code = _require_text(index_code, "index_code").upper()
    environ = _env(env)
    mode = _mode(environ)
    market_key = (environ.get("MARKET_DATA_API_KEY") or "").strip()
    symbols = _MARKET_SYMBOLS.get(index_code)
    if mode == "live" and symbols is None:
        raise ValueError(
            f"external_unsupported_index: no live public/provider source configured "
            f"for index_code {index_code!r}; supported: {sorted(_MARKET_SYMBOLS)}."
        )
    provider_name = (
        "fake" if mode == "fake" else ("twelvedata" if market_key else "frankfurter_or_stooq")
    )

    def produce() -> dict[str, Any]:
        retrieved_at = _now_iso()
        if mode == "fake":
            return _envelope(
                {
                    "index_code": index_code,
                    "value": _derived_number(f"market:{index_code}", 50.0, 250.0),
                    "retrieved_at": retrieved_at,
                    "summary": _synthetic_text(index_code),
                },
                provider="fake",
                source_url=_fake_source_url("market", index_code),
                mode=mode,
                retrieved_at=retrieved_at,
            )
        assert symbols is not None  # checked above for live mode
        twelve_symbol, stooq_symbol, fx_pair = symbols
        if market_key:
            source_url = "https://api.twelvedata.com/price"
            data = _request_json(
                "twelvedata",
                "GET",
                source_url,
                transport=transport,
                timeout_seconds=timeout_seconds,
                params={"symbol": twelve_symbol},
                headers={"Authorization": f"apikey {market_key}"},
            )
            raw_value = data.get("price") if isinstance(data, dict) else None
            provider = "twelvedata"
        elif fx_pair is not None:
            source_url = "https://api.frankfurter.app/latest"
            data = _request_json(
                "frankfurter",
                "GET",
                source_url,
                transport=transport,
                timeout_seconds=timeout_seconds,
                params={"from": fx_pair[0], "to": fx_pair[1]},
            )
            rates = data.get("rates") if isinstance(data, dict) else None
            raw_value = rates.get(fx_pair[1]) if isinstance(rates, dict) else None
            provider = "frankfurter"
        else:
            source_url = "https://stooq.com/q/l/"
            resp = _request(
                "stooq",
                "GET",
                source_url,
                transport=transport,
                timeout_seconds=timeout_seconds,
                params={"s": stooq_symbol, "f": "sd2t2ohlcv", "h": "", "e": "csv"},
            )
            rows = list(csv.DictReader(io.StringIO(resp.text)))
            raw_value = rows[0].get("Close") if rows else None
            provider = "stooq"
        try:
            value = float(raw_value)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                f"external_invalid_response: {provider} returned no numeric value for {index_code}."
            ) from exc
        return _envelope(
            {"index_code": index_code, "value": value, "retrieved_at": retrieved_at},
            provider=provider,
            source_url=source_url,
            mode=mode,
            retrieved_at=retrieved_at,
        )

    key = f"get_market_indices|{mode}|{provider_name}|{lang}|{index_code}"
    return _cached(key, cache_ttl_seconds, produce)


def get_port_weather(
    port_code: str,
    *,
    lang: str = "ja",
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_seconds: float = 10.0,
    cache_ttl_seconds: float = 300.0,
    **_ignored: Any,
) -> dict[str, Any]:
    """Port wind/gust weather via the keyless Open-Meteo forecast API (live)."""
    port_code = _require_text(port_code, "port_code").upper()
    if port_code not in _PORTS:
        raise ValueError(f"external_unknown_port_code: {port_code!r}; supported: {sorted(_PORTS)}.")
    port_name, latitude, longitude = _PORTS[port_code]
    environ = _env(env)
    mode = _mode(environ)

    def produce() -> dict[str, Any]:
        retrieved_at = _now_iso()
        if mode == "fake":
            gust = _derived_number(f"weather:{port_code}", 2.0, 18.0)
            return _envelope(
                {
                    "port_code": port_code,
                    "port_name": port_name,
                    "gust_wind_speed_ms": gust,
                    "wind_speed_ms": round(gust * 0.7, 4),
                    "crane_suspension_threshold_ms": _CRANE_SUSPENSION_THRESHOLD_MS,
                    "advisory": f"[SYNTHETIC] {_synthetic_text(port_code)}",
                    "source_url": _fake_source_url("port-weather", port_code),
                    "retrieved_at": retrieved_at,
                },
                provider="fake",
                source_url=_fake_source_url("port-weather", port_code),
                mode=mode,
                retrieved_at=retrieved_at,
            )
        source_url = "https://api.open-meteo.com/v1/forecast"
        data = _request_json(
            "open_meteo",
            "GET",
            source_url,
            transport=transport,
            timeout_seconds=timeout_seconds,
            params={
                "latitude": latitude,
                "longitude": longitude,
                "current": "wind_speed_10m,wind_gusts_10m,weather_code",
                "wind_speed_unit": "ms",
                "timezone": "Asia/Tokyo",
            },
        )
        current = data.get("current") if isinstance(data, dict) else None
        if not isinstance(current, dict):
            raise RuntimeError("external_invalid_response: open_meteo returned no current block.")
        try:
            gust = float(current["wind_gusts_10m"])
            wind = float(current["wind_speed_10m"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(
                "external_invalid_response: open_meteo returned no numeric wind values."
            ) from exc
        if gust >= _CRANE_SUSPENSION_THRESHOLD_MS:
            advisory = (
                f"Gust {gust} m/s at/above {_CRANE_SUSPENSION_THRESHOLD_MS} m/s "
                "crane suspension threshold."
            )
        elif gust >= 10.0:
            advisory = "Strong breeze advisory; below 15 m/s suspension threshold."
        else:
            advisory = "Normal operations."
        return _envelope(
            {
                "port_code": port_code,
                "port_name": port_name,
                "gust_wind_speed_ms": gust,
                "wind_speed_ms": wind,
                "weather_code": current.get("weather_code"),
                "observed_at": current.get("time"),
                "crane_suspension_threshold_ms": _CRANE_SUSPENSION_THRESHOLD_MS,
                "advisory": advisory,
                "source_url": source_url,
                "retrieved_at": retrieved_at,
            },
            provider="open_meteo",
            source_url=source_url,
            mode=mode,
            retrieved_at=retrieved_at,
        )

    key = f"get_port_weather|{mode}|{lang}|{port_code}"
    return _cached(key, cache_ttl_seconds, produce)


def lookup_jp_regulation(
    topic: str,
    *,
    lang: str = "ja",
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_seconds: float = 10.0,
    cache_ttl_seconds: float = 300.0,
    **_ignored: Any,
) -> dict[str, Any]:
    """Japanese regulation lookup via the e-Gov laws API (live).

    Returns the matched law's title/number and a link to the official text;
    it does not paraphrase legal obligations — read ``source_url``.
    """
    topic = _require_text(topic, "topic")
    environ = _env(env)
    mode = _mode(environ)

    def produce() -> dict[str, Any]:
        retrieved_at = _now_iso()
        if mode == "fake":
            return _envelope(
                {
                    "topic": topic,
                    "regulation_title": f"[SYNTHETIC] Regulation for {topic}",
                    "summary": _synthetic_text(topic),
                    "source_url": _fake_source_url("jp-regulation", topic),
                    "retrieved_at": retrieved_at,
                },
                provider="fake",
                source_url=_fake_source_url("jp-regulation", topic),
                mode=mode,
                retrieved_at=retrieved_at,
            )
        api_url = "https://laws.e-gov.go.jp/api/2/laws"
        data = _request_json(
            "egov_laws",
            "GET",
            api_url,
            transport=transport,
            timeout_seconds=timeout_seconds,
            params={"law_title": topic},
        )
        laws: Any = None
        if isinstance(data, dict):
            laws = data.get("laws") or data.get("items") or data.get("results")
        elif isinstance(data, list):
            laws = data
        if not isinstance(laws, list) or not laws:
            raise RuntimeError(
                f"external_no_results: e-Gov laws API found no law matching {topic!r}."
            )
        first = laws[0] if isinstance(laws[0], dict) else {}
        law_info = first.get("law_info") or {}
        revision = first.get("revision_info") or {}
        title = revision.get("law_title") or first.get("law_title") or first.get("title") or topic
        law_id = law_info.get("law_id") or first.get("law_id")
        law_num = law_info.get("law_num") or first.get("law_num") or ""
        source_url = (
            f"https://laws.e-gov.go.jp/law/{quote(str(law_id), safe='')}" if law_id else api_url
        )
        summary = (
            f"{law_num} — official text at source_url; verify current provisions there "
            "before acting."
            if law_num
            else "Official text at source_url; verify current provisions there before acting."
        )
        return _envelope(
            {
                "topic": topic,
                "regulation_title": str(title),
                "summary": summary,
                "law_id": law_id,
                "law_num": law_num or None,
                "source_url": source_url,
                "retrieved_at": retrieved_at,
            },
            provider="egov_laws",
            source_url=source_url,
            mode=mode,
            retrieved_at=retrieved_at,
        )

    key = f"lookup_jp_regulation|{mode}|{lang}|{topic}"
    return _cached(key, cache_ttl_seconds, produce)
