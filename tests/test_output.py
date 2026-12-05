import csv
from datetime import datetime

from tracker.checks.base import OrganicResult, Reference, SerpResult, STATUS_INCOMPLETE, STATUS_NO_AIO, STATUS_OK
from tracker.match import match_citations
from tracker.output import CHECK_HEADERS, SUMMARY_HEADERS, CsvWriter, check_row, summarise

WHEN = datetime(2026, 11, 5, 9, 30)
V = "https://www.acmehub.example/acme/blog/x/"


def row(cluster, result):
    m = match_citations(result) if result.status == STATUS_OK else None
    return check_row(WHEN, result.query, cluster, result, m)


def test_check_row_ok_cited():
    r = row("genai", SerpResult("q", STATUS_OK, shown=True, references=[Reference(V, position=2)]))
    d = dict(zip(CHECK_HEADERS, r))
    assert d["date"] == "2026-11-05" and d["time"] == "09:30"
    assert d["ai overview shown"] == "yes" and d["acme cited"] == "yes" and d["position"] == 2


def test_rank_match_column_follows_organic_rank_and_is_filled():
    assert CHECK_HEADERS.index("rank match") == CHECK_HEADERS.index("organic rank") + 1
    r = SerpResult("q", STATUS_NO_AIO, organic=[
        OrganicResult("https://www.google.com/goto?url=CAESx", position=4, display_url="https://www.acmehub.example")])
    d = dict(zip(CHECK_HEADERS, check_row(WHEN, "q", "fde", r, match_citations(r))))
    assert d["organic rank"] == 4 and d["rank match"] == "domain"


def test_no_aio_and_failed_are_distinct():
    no = dict(zip(CHECK_HEADERS, row("genai", SerpResult("q", STATUS_NO_AIO))))
    bad = dict(zip(CHECK_HEADERS, row("genai", SerpResult.failed("q", "HTTP 500"))))
    assert no["check status"] == "no_aio" and no["ai overview shown"] == "no"
    assert bad["check status"] == "failed" and bad["ai overview shown"] == "" and bad["error"] == "HTTP 500"


def test_incomplete_row_has_aio_but_unknown_citation():
    d = dict(zip(CHECK_HEADERS, row("fde", SerpResult("q", STATUS_INCOMPLETE, shown=True))))
    assert d["check status"] == "incomplete" and d["ai overview shown"] == "yes"
    assert d["acme cited"] == "" and d["brand cited"] == ""


def test_summary_excludes_failed_from_rates():
    rows = [
        row("genai", SerpResult("a", STATUS_OK, shown=True, references=[Reference(V, position=1)])),
        row("genai", SerpResult("b", STATUS_OK, shown=True, references=[Reference("https://z.com", position=1)])),
        row("genai", SerpResult("c", STATUS_NO_AIO)),
        row("genai", SerpResult.failed("d", "x")),
        row("fde", SerpResult("e", STATUS_NO_AIO)),
    ]
    s = {r[0]: dict(zip(SUMMARY_HEADERS, r)) for r in summarise(rows)}
    g = s["genai"]
    assert (g["checks"], g["ok"], g["no_aio"], g["failed"]) == (4, 2, 1, 1)
    assert g["ai overview presence %"] == "66.7" and g["acme citation rate %"] == "50.0"
    assert s["fde"]["ai overview presence %"] == "0.0" and s["fde"]["acme citation rate %"] == ""
    assert summarise(rows)[-1][0] == "ALL" and s["ALL"]["checks"] == 5


def test_summary_leaves_incomplete_out_of_citation_rate():
    rows = [
        row("fde", SerpResult("a", STATUS_OK, shown=True, references=[Reference(V, position=1)])),
        row("fde", SerpResult("b", STATUS_INCOMPLETE, shown=True)),
        row("fde", SerpResult("c", STATUS_INCOMPLETE, shown=True)),
        row("fde", SerpResult("d", STATUS_NO_AIO)),
    ]
    f = dict(zip(SUMMARY_HEADERS, summarise(rows)[0]))
    assert f["incomplete"] == 2
    assert f["acme citation rate %"] == "100.0"  # 1 cited / 1 ok; incomplete not in denominator
    assert f["ai overview presence %"] == "75.0"    # 3 AIOs detected / 4 successful checks
    assert f["incomplete rate %"] == "66.7"         # 2 incomplete / 3 AIOs detected


def test_csv_writer_appends(tmp_path):
    w = CsvWriter(tmp_path)
    w.append_checks([["a"] * len(CHECK_HEADERS)])
    w.append_checks([["b"] * len(CHECK_HEADERS)])
    lines = list(csv.reader(open(tmp_path / "checks.csv")))
    assert lines[0] == CHECK_HEADERS and len(lines) == 3
    assert len(w.read_checks()) == 2


def test_prompt_row_has_source_and_brand_tag():
    from tracker.output import PROMPT_HEADERS, prompt_row
    from tracker.prompts import Candidate, Decision

    d = Decision(candidate=Candidate("fde hub course fees", "fde", "", source="gsc", brand_tag="competitor"),
                 status="active", reason="kept: GSC match", sources=["gsc: fde hub course fees (800 impr)"])
    row = dict(zip(PROMPT_HEADERS, prompt_row(d)))
    assert row["source"] == "gsc" and row["brand tag"] == "competitor"


def test_check_row_records_the_brand_page_and_summary_has_any_page_rate():
    r = SerpResult("q", STATUS_OK, shown=True, references=[Reference("https://x.com/a", position=1),
                                                            Reference("https://www.acmepro.example/academy/fde/", position=2)])
    d = dict(zip(CHECK_HEADERS, check_row(WHEN, "q", "fde", r, match_citations(r))))
    assert (d["acme cited"], d["brand cited"], d["brand url"], d["brand position"]) == (
        "no", "yes", "https://www.acmepro.example/academy/fde/", 2)
    assert d["our pages"] == "#2 https://www.acmepro.example/academy/fde/" and d["acme match"] == ""
    ib = SerpResult("q2", STATUS_OK, shown=True, references=[Reference("https://www.acmehub.example/courses/fde", position=1)])
    d2 = dict(zip(CHECK_HEADERS, check_row(WHEN, "q2", "fde", ib, match_citations(ib))))
    summary = {(row[0], row[1]): dict(zip(SUMMARY_HEADERS, row)) for row in summarise([list(d.values()), list(d2.values())])}
    assert summary[("fde", "")]["any page citation rate %"] == "50.0"   # the AcmeHub page counts; AcmePro doesn't


def test_our_pages_round_trip():
    from tracker.match import OurPage
    from tracker.output import format_our_pages, parse_our_pages

    pages = [OurPage("https://www.acmehub.example/acme/blog/x/", 3, "AcmeHub"),
             OurPage("https://www.acmehub.example/acme/blog/y/", 4, "AcmeHub", "fuzzy_title"),
             OurPage("", 6, "AcmePro", "domain_only"), OurPage("https://www.acmepro.example/topics/y/", None, "AcmePro")]
    text = format_our_pages(pages)
    assert text == ("#3 https://www.acmehub.example/acme/blog/x/ | #4 [fuzzy_title] https://www.acmehub.example/acme/blog/y/"
                    " | #6 [domain_only] AcmePro page (URL hidden) | #? https://www.acmepro.example/topics/y/")
    assert parse_our_pages(text) == pages and parse_our_pages("") == []
    # rows written before match methods: [title] was a fuzzy title match, [label] domain only
    old = "#4 [title] https://www.acmehub.example/acme/blog/y/ | #6 [label] AcmePro page (URL hidden)"
    assert parse_our_pages(old) == pages[1:3]
