import json

import pytest
import requests

from tests.conftest import FIXTURES
from tracker.checks import CallBudget, get_provider
from tracker.checks.base import STATUS_FAILED, STATUS_INCOMPLETE, STATUS_NO_AIO, STATUS_OK
from tracker.checks.brightdata import ENDPOINT, BrightDataProvider, parse_response
from tracker.config import Blog
from tracker.match import match_citations

# real capture of "fde engineer course fee", desktop, 2026-11-16. Gitignored (it holds Google's
# response headers), so the test that reads it is skipped where it isn't present, e.g. in CI.
CAPTURE = FIXTURES / "brightdata/aio_fde_engineer_course_fee_desktop.json"
# post title and SEO title (the page's <title>, read 2026-11-16) of the real fees blog
FEES_BLOG = Blog("Forward Deployed Engineer Course Fees in India: Cost, Duration & What's Included (2026)",
                 "fde course fees", "https://www.acmehub.example/acme/blog/forward-deployed-engineer-course-fees-in-india/",
                 "fde", seo_title="Forward Deployed Engineer Course Fees in India: 2026 Guide")
SKILLS_BLOG = Blog("Forward Deployed Engineer Skills: What AI Companies Actually Hire For in 2026",
                   "forward deployed engineer skills",
                   "https://www.acmehub.example/acme/blog/forward-deployed-engineer-skills/", "fde")


class FakeResponse:
    def __init__(self, status_code=200, body=None, text=""):
        self.status_code, self._body, self.text = status_code, body, text

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def make(responses, **kw):
    session = FakeSession(responses)
    return BrightDataProvider("key", "serp_zone", session=session, backoffs=(0, 0), **kw), session


def envelope(serp, status=200):
    """Bright Data wraps Google's status and headers around the parsed SERP, as a JSON string."""
    return {"status_code": status, "headers": {}, "body": json.dumps(serp)}


SERP = {"organic": [{"link": "https://www.acmehub.example/acme/blog/x/", "title": "X", "rank": 3,
                     "display_link": "https://www.acmehub.example › acme › blog"}],
        "ai_overview": {"texts": [{"links": [{"href": "https://inline.example/only-inline"}]}],
                        "references": [{"href": "https://fde.hub/course", "title": "FDE course", "index": 0},
                                       {"href": "https://www.acmehub.example",
                                        "title": "Forward Deployed Engineer Course Fees in India: 2026 Guide", "index": 1},
                                       {"href": "https://www.udemy.com", "title": "FDE 2026 - Udemy", "index": 2}]}}


def test_request_shape():
    provider, session = make([FakeResponse(body=envelope(SERP))])
    assert provider.fetch_ai_overview("fde engineer course fee").status == STATUS_OK
    call = session.calls[0]
    assert call["url"] == ENDPOINT == "https://api.brightdata.com/request" and call["timeout"] == 60
    assert call["headers"]["Authorization"] == "Bearer key"
    assert call["json"] == {"zone": "serp_zone", "format": "json", "data_format": "parsed",
                            "url": "https://www.google.com/search?q=fde+engineer+course+fee&gl=in&hl=en&brd_ai_overview=2"}


def test_references_not_inline_links_and_position_is_index_plus_one():
    result = parse_response("q", envelope(SERP))
    assert [(r.url, r.position) for r in result.references] == [
        ("https://fde.hub/course", 1), ("https://www.acmehub.example", 2), ("https://www.udemy.com", 3)]
    assert [r.url_hidden for r in result.references] == [False, True, True]
    assert result.organic[0].position == 3 and result.organic[0].display_url == "https://www.acmehub.example"


def test_bare_acmehub_domain_is_matched_by_title_then_label():
    result = parse_response("q", envelope(SERP))
    m = match_citations(result, [FEES_BLOG])  # the AIO title is the blog's SEO title: exact
    assert (m.acme_cited, m.cited_url, m.position, m.match_method) == (True, FEES_BLOG.url, 2, "exact_title")
    assert m.aio_source_title == "Forward Deployed Engineer Course Fees in India: 2026 Guide"
    assert m.competing_domains == ["fde.hub", "udemy.com"]  # bare competitor domains still count
    m = match_citations(result, [SKILLS_BLOG])  # no blog title matches: domain only, not a blog
    assert not m.acme_cited and m.brand_cited and [p.name for p in m.our_pages] == ["AcmeHub page (URL hidden)"]
    assert (m.match_method, m.cited_url) == ("domain_only", "")


def test_body_as_object_no_aio_and_no_sources():
    assert parse_response("q", {"organic": []}).status == STATUS_NO_AIO
    no_refs = parse_response("q", envelope({"ai_overview": {"texts": []}}))
    assert no_refs.status == STATUS_INCOMPLETE and no_refs.shown
    assert parse_response("q", envelope(SERP, status=429)).status == STATUS_FAILED
    assert parse_response("q", {"body": "not json"}).status == STATUS_FAILED


def test_retries_twice_then_fails():
    budget = CallBudget(10)
    provider, session = make([requests.ConnectionError("reset"), FakeResponse(503, text="busy"),
                              FakeResponse(503, text="still busy")], budget=budget)
    result = provider.fetch_ai_overview("q")
    assert result.status == STATUS_FAILED and "still busy" in result.error and budget.used == 3
    assert BrightDataProvider("k", "z").backoffs == (10.0, 30.0)
    provider, session = make([FakeResponse(401, text="bad key")])
    assert provider.fetch_ai_overview("q").status == STATUS_FAILED and len(session.calls) == 1


def test_failed_render_is_retried_twice_with_its_reason():
    failed = {"status_code": 502, "body": "", "headers": {"x-brd-error-code": "expect_element",
                                                          "x-brd-error": 'waiting for selector "#main" failed'}}
    provider, session = make([FakeResponse(body=failed), FakeResponse(body=envelope(SERP))])
    assert provider.fetch_ai_overview("q").status == STATUS_OK and len(session.calls) == 2
    provider, session = make([FakeResponse(body=failed), FakeResponse(body=failed), FakeResponse(body=envelope(SERP))])
    assert provider.fetch_ai_overview("q").status == STATUS_OK and len(session.calls) == 3
    provider, session = make([FakeResponse(body=failed)] * 3)
    result = provider.fetch_ai_overview("q")
    assert result.status == STATUS_FAILED and result.error == "Bright Data status 502: expect_element"
    assert len(session.calls) == 3  # two retries, then the caller's DataForSEO fallback


def test_recheck_makes_up_to_two_requests_counted_apart_from_the_first_pass():
    failed = {"status_code": 502, "body": "", "headers": {"x-brd-error-code": "captcha"}}
    provider, session = make([FakeResponse(body=failed), FakeResponse(body=envelope(SERP))])
    assert provider.recheck("q", attempts=2).status == STATUS_OK and len(session.calls) == 2
    provider, session = make([FakeResponse(body=failed)] * 5)
    result = provider.recheck("q", attempts=2)
    assert result.status == STATUS_FAILED and result.error == "Bright Data status 502: captcha"
    assert len(session.calls) == 2
    assert provider.stats["recheck calls"] == 2 and provider.stats["queries"] == 0


def test_get_provider_needs_key_and_zone_and_desktop(monkeypatch):
    with pytest.raises(ValueError, match="BRIGHTDATA_API_KEY"):
        get_provider("brightdata", device="desktop")
    monkeypatch.setenv("BRIGHTDATA_API_KEY", "k")
    monkeypatch.setenv("BRIGHTDATA_ZONE", "z")
    assert isinstance(get_provider("brightdata", device="desktop"), BrightDataProvider)
    with pytest.raises(ValueError, match="desktop only"):
        get_provider("brightdata", device="mobile")


@pytest.mark.skipif(not CAPTURE.exists(), reason="Bright Data capture is local only (gitignored)")
def test_real_capture_finds_acmehub_at_4_by_title():
    result = parse_response("fde engineer course fee", json.loads(CAPTURE.read_text()))
    assert result.status == STATUS_OK and len(result.references) == 8
    assert result.references[3].url == "https://www.acmehub.example" and result.references[3].position == 4
    m = match_citations(result, [FEES_BLOG, SKILLS_BLOG])
    assert (m.acme_cited, m.cited_url, m.position, m.match_method) == (True, FEES_BLOG.url, 4, "exact_title")
    assert [(p.position, p.match) for p in m.our_pages] == [(4, "exact_title")]
    assert "acmehub.example" not in m.competing_domains and len(m.competing_domains) == 7



def test_run_stats_count_first_try_answers_and_retries(caplog):
    import time
    from tracker import cli
    caplog.set_level("INFO")
    failed = {"status_code": 502, "body": "", "headers": {"x-brd-error-code": "expect_element"}}
    provider, _ = make([FakeResponse(body=envelope(SERP)), FakeResponse(body=failed), FakeResponse(body=envelope(SERP)),
                        FakeResponse(body=failed), FakeResponse(body=failed), FakeResponse(body=failed)])
    for q in ("a", "b", "c"):
        provider.fetch_ai_overview(q)
    assert dict(provider.stats) == {"queries": 3, "first try": 1, "retries": 3, "failed": 1}
    cli.log_run_stats("checks", 3, time.monotonic() - 125, 6, [provider])
    assert "run time 2m05s: 3 checks on 6 workers" in caplog.text
    assert "Bright Data: 33% answered on the first try (1 of 3); 3 retries; 1 failed after retries" in caplog.text



def test_an_html_error_page_becomes_one_short_line():
    page = "<html>\r\n<head><title>504 Gateway Time-out</title></head>\r\n<body>\n<center><h1>504 Gateway Time-out</h1>"
    provider, _ = make([FakeResponse(504, text=page)] * 3)
    assert provider.fetch_ai_overview("q").error == "HTTP 504: 504 Gateway Time-out 504 Gateway Time-out"
