import pytest

from tracker.checks.base import OrganicResult, Reference, SerpResult, STATUS_OK
from tracker.checks.serphouse import parse_response
from tracker.match import (is_brand, is_google_redirect, is_acme, match_citations, normalise_url,
                           unwrap_google_redirect)

BASE = "acmehub.example/acme/blog/fde-guide"


@pytest.mark.parametrize("url", [
    "https://www.acmehub.example/acme/blog/fde-guide/",
    "http://acmehub.example/acme/blog/fde-guide",
    "https://www.acmehub.example/acme/blog/fde-guide/?utm_source=google&utm_medium=x",
    "https://www.acmehub.example/acme/blog/fde-guide/#:~:text=fees",
    "https://www.acmehub.example/acme/blog/fde-guide/amp/",
    "https://amp.acmehub.example/acme/blog/fde-guide",
    "https://www.google.com/amp/s/www.acmehub.example/acme/blog/fde-guide/amp/",
    "HTTPS://WWW.AcmeHub.example/Acme/Blog/FDE-Guide",
])
def test_normalise_variants_collapse(url):
    assert normalise_url(url) == BASE


def test_plain_google_redirects_are_decoded_before_matching():
    # Constructed examples of the readable redirect forms (not from a capture).
    q = "https://www.google.com/url?q=https%3A%2F%2Fwww.acmehub.example%2Facme%2Fblog%2Ffde-guide%2F&sa=U"
    goto = "https://www.google.com/goto?url=https://www.acmehub.example/acme/blog/fde-guide/?utm_source=x"
    for link in (q, goto):
        assert normalise_url(link) == BASE
        assert is_acme(link)


def test_real_mobile_goto_link_is_opaque(load_fixture):
    # Real SERPHouse mobile organic link (raw8, position 1, McKinsey): the url= value is an
    # encrypted token, not a URL, so it can't be decoded.
    link = load_fixture("serphouse/aio_what_is_fde_mobile.json")["results"]["results"]["organic"][0]["link"]
    assert link.startswith("https://www.google.com/goto?url=CAES")
    assert is_google_redirect(link)
    assert unwrap_google_redirect(link) is None
    assert normalise_url(link) == "google.com/goto"
    assert not is_acme(link) and not is_brand(link)


def test_non_redirects_untouched():
    url = "https://www.linkedin.com/posts/x?utm_source=share"
    assert not is_google_redirect(url) and unwrap_google_redirect(url) == url
    assert not is_google_redirect("https://www.google.com/search?q=x")


def test_acme_vs_brand():
    assert is_acme("https://www.acmehub.example/acme/blog/x/")
    assert not is_acme("https://www.acmehub.example/acme/")  # hub, not a blog post
    assert not is_acme("https://www.acmehub.example/acme-blog/x")
    assert is_brand("https://www.acmehub.example/courses/x")
    assert is_brand("https://www.acmepro.example/topics/x")
    assert is_brand("https://blog.acmepro.example/x")
    assert not is_brand("https://www.acmehub.example/acme/blog/x")
    assert not is_brand("https://notacmepro.example/x")


def test_match_brand_and_competitors():
    r = SerpResult(query="q", status=STATUS_OK, shown=True, references=[
        Reference("https://www.acmehub.example/acme/blog/x/?utm_source=x", position=1),
        Reference("https://www.example-edu.com/full-stack", position=2),
        Reference("https://www.acmepro.example/courses/full-stack-developer/", position=3),
    ], organic=[OrganicResult("https://www.example-edu.com/a", position=1),
                OrganicResult("https://www.acmehub.example/acme/blog/x/", position=2)])
    m = match_citations(r)
    assert m.acme_cited and m.position == 1
    assert m.brand_cited and m.brand_urls == ["https://www.acmepro.example/courses/full-stack-developer/"]
    assert m.competing_domains == ["example-edu.com"]
    assert m.organic_rank == 2 and m.rank_match == "url"


def test_match_real_fixture(load_fixture):
    m = match_citations(parse_response("q", load_fixture("serphouse/aio_what_is_fde_mobile.json")))
    assert not m.acme_cited and not m.brand_cited
    assert m.competing_domains == ["linkedin.com", "iit.edu", "posthog.com", "roadmap.sh", "nareshit.com"]


def test_no_acme():
    r = SerpResult(query="q", status=STATUS_OK, shown=True,
                   references=[Reference("https://a.com/1", position=1), Reference("https://b.com", position=2)],
                   organic=[OrganicResult("https://a.com/1", position=1)])
    m = match_citations(r)
    assert not m.acme_cited and m.position is None and m.organic_rank is None
    assert m.competing_domains == ["a.com", "b.com"]


def test_acme_position_is_first_occurrence():
    r = SerpResult(query="q", status=STATUS_OK, shown=True, references=[
        Reference("https://a.com", position=1),
        Reference("https://www.acmehub.example/acme/blog/one/", position=2),
        Reference("https://www.acmehub.example/acme/blog/two/", position=3),
    ])
    m = match_citations(r)
    assert m.position == 2 and m.cited_url.endswith("/one/")


def _with_organic(load_fixture, name, edits):
    """Real fixture with some organic results edited, to place Acme/acmehub in the SERP."""
    body = load_fixture(name)
    organic = body["results"]["results"]["organic"]
    for i, fields in edits.items():
        organic[i].update(fields)
    return parse_response("q", body)


def test_rank_domain_level_when_goto_link_is_opaque(load_fixture):
    # raw5: all 8 organic links are opaque goto redirects. Put acmehub.example at position 3.
    r = _with_organic(load_fixture, "serphouse/incomplete_fde_salary_india_mobile.json",
                      {2: {"displayed_link": "https://www.acmehub.example"}})
    assert r.organic[2].url.startswith("https://www.google.com/goto?url=")
    m = match_citations(r)
    assert m.organic_rank == 3 and m.rank_match == "domain"


def test_rank_url_level_beats_domain_level(load_fixture):
    # raw8: position 2 is a real (non-redirect) link. Make it a Acme URL; position 1 shows acmehub.example.
    r = _with_organic(load_fixture, "serphouse/aio_what_is_fde_mobile.json", {
        0: {"displayed_link": "https://www.acmehub.example"},
        1: {"link": "https://www.acmehub.example/acme/blog/forward-deployed-engineer/?utm_source=x"},
    })
    m = match_citations(r)
    assert m.organic_rank == 2 and m.rank_match == "url"


def test_rank_not_found_in_real_fixture(load_fixture):
    m = match_citations(parse_response("q", load_fixture("serphouse/aio_what_is_fde_mobile.json")))
    assert m.organic_rank is None and m.rank_match == ""


def test_social_results_without_display_url_never_match():
    r = SerpResult(query="q", status=STATUS_OK, organic=[
        OrganicResult("https://www.google.com/goto?url=CAESopaque", position=1, display_url="")])
    assert match_citations(r).rank_match == ""


def test_page_kind():
    from tracker.match import page_kind

    assert page_kind("https://www.acmehub.example/acme/blog/x/") == "blog"
    assert page_kind("https://www.acmepro.example/academy/fde-program/") == "program page"
    assert page_kind("https://www.acmehub.example/courses/x") == "program page"
    assert page_kind("https://www.acmepro.example/topics/x") == "other page"
    assert page_kind("https://fde.hub/") == "" and page_kind("") == ""


def test_brand_site():
    from tracker.match import brand_site

    assert brand_site("https://www.acmehub.example/acme/blog/x/") == "AcmeHub"
    assert brand_site("https://www.acmepro.example/academy/fde-program/") == "AcmePro"
    assert brand_site("https://fde.hub/") == "" and brand_site("") == ""


def test_brand_position_is_the_first_brand_reference():
    r = SerpResult("q", "ok", shown=True, references=[
        Reference("https://a.com/x", position=1), Reference("https://www.acmepro.example/academy/x", position=2),
        Reference("https://www.acmehub.example/courses/y", position=3)])
    m = match_citations(r)
    assert m.brand_cited and m.brand_position == 2 and len(m.brand_urls) == 2


def test_every_one_of_our_pages_is_recorded_once_in_order():
    blog = "https://www.acmehub.example/acme/blog/fde-fees/"
    r = SerpResult("q", "ok", shown=True, references=[
        Reference("https://www.acmepro.example/topics/x/", position=1), Reference("https://a.com/x", position=2),
        Reference(blog, position=3), Reference("https://acmepro.example/topics/x?utm_source=g", position=4),
        Reference("https://www.acmehub.example/courses/y", position=5)])
    m = match_citations(r)
    assert [(p.url, p.position, p.site, p.match) for p in m.our_pages] == [
        ("https://www.acmepro.example/topics/x/", 1, "AcmePro", "exact_url"), (blog, 3, "AcmeHub", "exact_url"),
        ("https://www.acmehub.example/courses/y", 5, "AcmeHub", "exact_url")]
    assert (m.acme_cited, m.brand_cited, m.position, m.brand_position) == (True, True, 3, 1)
    assert (m.match_method, m.acme_probable) == ("exact_url", False)  # judged on the Acme page


def test_title_match_methods_exact_ambiguous_fuzzy_and_none():
    from tracker.config import Blog
    from tracker.match import match_blog_title, normalise_title

    fees = Blog("FDE Course Fees in India: Cost & Duration (2026)", "fde fees",
                "https://www.acmehub.example/acme/blog/fde-fees/", "fde", seo_title="FDE Course Fees in India: 2026 Guide")
    roadmap = Blog("GenAI Engineer Roadmap 2026", "genai roadmap", "https://www.acmehub.example/acme/blog/genai-roadmap/")
    assert normalise_title("FDE Course Fees in India: 2026 Guide - AcmeHub") == "fde course fees in india 2026 guide"
    assert normalise_title("GenAI Engineer Roadmap 2026 | AcmePro.example") == "genai engineer roadmap 2026"
    # equal to the SEO title, or the post title, of exactly one blog: exact
    assert match_blog_title("FDE Course Fees in India: 2026 Guide - AcmeHub", [fees, roadmap]) == (fees, "exact_title")
    assert match_blog_title("fde course fees in india cost duration 2026", [fees, roadmap]) == (fees, "exact_title")
    # equal to two blogs' titles: ambiguous, so only probable
    twin = Blog("GenAI Engineer Roadmap 2026", "genai", "https://www.acmehub.example/acme/blog/genai-roadmap-2/")
    blog, method = match_blog_title("GenAI Engineer Roadmap 2026", [roadmap, twin])
    assert method == "fuzzy_title" and blog in (roadmap, twin)
    # truncated to under 6 words: only similar; unrelated: none
    assert match_blog_title("FDE Course Fees ...", [fees, roadmap]) == (fees, "fuzzy_title")
    assert match_blog_title("Python Interview Questions", [fees, roadmap]) == (None, "")


def test_fuzzy_title_is_probable_and_domain_only_is_brand_without_a_url():
    from tracker.config import Blog

    blog = Blog("FDE Course Fees in India: Cost & Duration (2026)", "fde fees",
                "https://www.acmehub.example/acme/blog/fde-fees/", "fde")
    goto = "https://google.com/goto?url=CAESabc"
    r = SerpResult("q", "ok", shown=True, references=[
        Reference(goto, title="FDE Course Fees in ...", source="AcmeHub", position=2),
        Reference(goto + "2", title="AcmePro Academy", source="AcmePro", position=5)])
    m = match_citations(r, [blog])
    assert (m.acme_cited, m.cited_url, m.position, m.acme_probable) == (False, "", None, True)
    assert (m.match_method, m.aio_source_title) == ("fuzzy_title", "FDE Course Fees in ...")
    assert (m.brand_cited, m.brand_position, m.brand_urls) == (True, 5, [])  # the AcmePro link: domain only
    assert [p.match for p in m.our_pages] == ["fuzzy_title", "domain_only"]


DEVOPS = "https://www.acmehub.example/acme/blog/forward-deployed-engineer-vs-devops-engineer/"


def test_truncated_title_matches_by_unique_prefix():
    from tracker.config import Blog
    from tracker.match import match_blog_title, truncated_prefix

    # the real blog: its SEO title carries a " - Acme Blog" suffix; the AI Overview cut the title short
    devops = Blog("Forward Deployed Engineer vs DevOps Engineer: The Real Differences, and What Transfers", "fde vs devops",
                  DEVOPS, "fde", seo_title="Forward Deployed Engineer vs DevOps Engineer: The Real Differences, and What "
                                           "Transfers - Acme Blog")
    other = Blog("Forward Deployed Engineer vs Software Engineer: Key Differences", "fde vs swe",
                 "https://www.acmehub.example/acme/blog/fde-vs-swe/", "fde")
    aio = "Forward Deployed Engineer vs DevOps Engineer: The Real ..."
    assert truncated_prefix(aio) == "forward deployed engineer vs devops engineer the real"
    assert truncated_prefix("Forward Deployed Engineer vs DevOps Engineer… - AcmeHub") == \
        "forward deployed engineer vs devops engineer"
    assert truncated_prefix("No ellipsis here at all today") == ""
    assert match_blog_title(aio, [devops, other]) == (devops, "exact_title_prefix")
    assert match_blog_title("Forward Deployed Engineer vs DevOps Engineer: The Real Differences, and What Transfers",
                            [devops, other]) == (devops, "exact_title")  # the SEO title's suffix is ignored
    # a prefix that begins two blogs' titles: probable only
    blog, method = match_blog_title("Forward Deployed Engineer vs ...", [devops, other])
    assert method == "fuzzy_title"  # under 6 words, so not a prefix match either way
    twin = Blog("Forward Deployed Engineer vs DevOps Engineer: The Real Story", "x",
                "https://www.acmehub.example/acme/blog/fde-vs-devops-story/", "fde")
    blog, method = match_blog_title(aio, [devops, twin, other])
    assert method == "fuzzy_title" and blog in (devops, twin)


def test_truncated_prefix_match_is_a_acme_citation():
    from tracker.config import Blog

    devops = Blog("Forward Deployed Engineer vs DevOps Engineer: The Real Differences, and What Transfers", "fde vs devops",
                  DEVOPS, "fde")
    r = SerpResult("q", "ok", shown=True, references=[Reference(
        "https://google.com/goto?url=CAESxyz", title="Forward Deployed Engineer vs DevOps Engineer: The Real ...",
        source="AcmeHub", position=9)])
    m = match_citations(r, [devops])
    assert (m.acme_cited, m.cited_url, m.position, m.acme_probable, m.match_method, m.acme_match) == (
        True, DEVOPS, 9, False, "exact_title_prefix", "title")
