"""Bright Data SERP API adapter.

Endpoint: POST https://api.brightdata.com/request, `Authorization: Bearer BRIGHTDATA_API_KEY`, body
{"zone": BRIGHTDATA_ZONE, "url": <google.com search URL>, "format": "json", "data_format": "parsed"}.
The search URL sets gl=in, hl=en and `brd_ai_overview=2`, which asks Bright Data to wait for the AI
Overview. Desktop only for now (no `brd_mobile`).

Response shape (from a real capture in tests/fixtures/brightdata/, 2026-11-16):
  status_code, headers, body: the page's status and headers; `body` is the parsed SERP as a JSON string.
                          A failed render comes back as HTTP 200 with status_code 502, an empty body
                          and the reason in headers x-brd-error-code / x-brd-error (e.g. expect_element,
                          "waiting for selector #main failed"); it is retried twice, after 10 s and 30 s
  body.ai_overview        texts[] (texts[].links are inline links only, not used) and references[]
                          (href, title, index): the sources list, position = index + 1
  body.organic[]          link, title, rank, display_link
No `ai_overview` key = no AI Overview shown.

Many reference hrefs are bare domains (`https://www.acmehub.example`): the page URL isn't given.
They are marked `url_hidden` with the domain as the site label, so matching treats them like hidden
google.com/goto links: our site from the label, a Acme blog by title.
"""
from __future__ import annotations

import html
import json
import logging
import re
import threading
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import quote_plus, urlsplit

import requests

from .base import (
    STATUS_FAILED,
    STATUS_INCOMPLETE,
    STATUS_NO_AIO,
    STATUS_OK,
    CallBudget,
    OrganicResult,
    Reference,
    SerpProvider,
    SerpResult,
    query_label,
    site_url,
)

log = logging.getLogger(__name__)

ENDPOINT = "https://api.brightdata.com/request"
RETRY_BACKOFFS = (10.0, 30.0)  # a failed render often succeeds a little later
SEARCH_URL = "https://www.google.com/search?q={q}&gl=in&hl=en&brd_ai_overview=2"


class BrightDataProvider(SerpProvider):
    name = "brightdata"

    def __init__(self, api_key: str, zone: str, budget: Optional[CallBudget] = None, device: str = "desktop",
                 session: Optional[requests.Session] = None, timeout: int = 60,
                 backoffs: Sequence[float] = RETRY_BACKOFFS):
        if not api_key or not zone:
            raise ValueError("BRIGHTDATA_API_KEY and BRIGHTDATA_ZONE must be set")
        if device != "desktop":
            raise ValueError("the Bright Data adapter checks desktop only")
        self.api_key = api_key
        self.zone = zone
        self.budget = budget
        self.device = device
        self._session = session  # one per worker thread unless a session is given
        self._local = threading.local()
        self.timeout = timeout
        self.backoffs = tuple(backoffs)  # one retry per entry, after that many seconds
        # per run, for the run log: queries, answered on the first attempt, retries made, failed after retries
        self.stats: Counter = Counter()
        self._stats_lock = threading.Lock()

    @property
    def session(self) -> requests.Session:
        if self._session is not None:
            return self._session
        if not hasattr(self._local, "session"):
            self._local.session = requests.Session()
        return self._local.session

    def _count(self, attempt: int, result: SerpResult) -> SerpResult:
        with self._stats_lock:
            self.stats["queries"] += 1
            self.stats["retries"] += attempt
            self.stats["first try"] += attempt == 0 and result.status != STATUS_FAILED
            self.stats["failed"] += result.status == STATUS_FAILED
        return result

    def fetch_ai_overview(self, query: str, retry_incomplete: bool = True) -> SerpResult:
        """One request, retried up to len(backoffs) times (after 10 s, then 30 s) on a network error, 429 or
        5xx, from the API or a failed render ("502 expect_element"). Every attempt counts against the
        budget. `brd_ai_overview=2` already waits for a late AI Overview, so there's no incomplete retry."""
        return self._count(*self._fetch(query, self.backoffs))

    def recheck(self, query: str, attempts: int = 2) -> SerpResult:
        """The end-of-run retry pass: up to `attempts` requests in all, the first backoff apart. Counted
        apart from the first pass, so the run log's first-try rate stays the first pass's."""
        gaps = (self.backoffs[0] if self.backoffs else 0.0,) * (attempts - 1)
        attempt, result = self._fetch(query, gaps)
        with self._stats_lock:
            self.stats["recheck calls"] += attempt + 1
        return result

    def _fetch(self, query: str, backoffs: Sequence[float]):
        """(index of the last attempt, result): one request, retried once per entry of `backoffs`."""
        payload = {"zone": self.zone, "url": SEARCH_URL.format(q=quote_plus(query)), "format": "json",
                   "data_format": "parsed"}
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        last_error = "unknown error"
        attempts = len(backoffs) + 1
        for attempt in range(attempts):
            if attempt:
                log.warning("Bright Data attempt %d/%d for %s failed (%s); retrying in %.0fs", attempt, attempts,
                            query_label(query), last_error, backoffs[attempt - 1])
                time.sleep(backoffs[attempt - 1])
            if self.budget is not None:
                self.budget.spend()
            try:
                resp = self.session.post(ENDPOINT, json=payload, headers=headers, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = f"request error: {type(exc).__name__}"
                continue
            if resp.status_code == 200:
                try:
                    body = resp.json()
                except ValueError:
                    return attempt, SerpResult.failed(query, "response was not JSON")
                result = parse_response(query, body)
                if not (result.status == STATUS_FAILED and _retryable(body)):
                    return attempt, result
                last_error = result.error or last_error
                continue
            last_error = f"HTTP {resp.status_code}: {_one_line(resp.text)}"
            if resp.status_code < 500 and resp.status_code != 429:
                break  # bad key or zone: retrying won't help
        return attempt, SerpResult.failed(query, last_error)


def _one_line(text: str, limit: int = 200) -> str:
    """An error body as one short line: an nginx error page becomes its text ("504 Gateway Time-out")."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return " ".join(text.split())[:limit]


def _retryable(response: Any) -> bool:
    code = response.get("status_code") if isinstance(response, dict) else None
    return isinstance(code, int) and (code >= 500 or code == 429)


def _serp(response: Any) -> Optional[Dict[str, Any]]:
    """The parsed SERP: `body` of the response (a JSON string or an object), or the response itself."""
    body = response.get("body", response) if isinstance(response, dict) else response
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return None
    return body if isinstance(body, dict) else None


def parse_response(query: str, response: Any) -> SerpResult:
    """Turn a Bright Data response into a SerpResult. Pure function, tested offline."""
    if isinstance(response, dict) and isinstance(response.get("status_code"), int) and response["status_code"] != 200:
        headers = {str(k).lower(): v for k, v in (response.get("headers") or {}).items()}
        reason = headers.get("x-brd-error-code") or headers.get("x-brd-error") or "no reason given"
        return SerpResult.failed(query, f"Bright Data status {response['status_code']}: {reason}", response)
    body = _serp(response)
    if body is None:
        return SerpResult.failed(query, "no parsed SERP in response", response if isinstance(response, dict) else None)
    organic = _parse_organic(body.get("organic") or [])
    aio = body.get("ai_overview")
    if not isinstance(aio, dict):
        return SerpResult(query=query, status=STATUS_NO_AIO, organic=organic, raw=body)
    refs = _parse_references(aio)
    return SerpResult(query=query, status=STATUS_OK if refs else STATUS_INCOMPLETE, shown=True, references=refs,
                      organic=organic, raw=body)


def _text(value: Any) -> str:
    return html.unescape(str(value or "")).strip()


def _bare_domain(url: str) -> str:
    """'https://www.acmehub.example' -> 'acmehub.example'; '' when the URL has a path or query."""
    parts = urlsplit(url)
    if parts.path.strip("/") or parts.query:
        return ""
    host = parts.netloc.lower()
    return host[4:] if host.startswith("www.") else host


def _parse_references(aio: Dict[str, Any]) -> List[Reference]:
    refs: List[Reference] = []
    for item in aio.get("references") or []:
        if not isinstance(item, dict):
            continue
        url = item.get("href")
        if not isinstance(url, str) or not url:
            continue
        index = item.get("index")
        position = index + 1 if isinstance(index, int) else len(refs) + 1
        domain = _bare_domain(url)
        refs.append(Reference(url=url, title=_text(item.get("title")), position=position, source=domain,
                              url_hidden=bool(domain)))
    return sorted(refs, key=lambda r: r.position)


def _parse_organic(items: List[Any]) -> List[OrganicResult]:
    out: List[OrganicResult] = []
    for i, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        url = item.get("link")
        if not isinstance(url, str) or not url:
            continue
        rank = item.get("rank")
        out.append(OrganicResult(url=url, title=_text(item.get("title")), position=rank if isinstance(rank, int) else i,
                                 display_url=site_url(item.get("display_link"))))
    return out


__all__ = ["BrightDataProvider", "parse_response"]
