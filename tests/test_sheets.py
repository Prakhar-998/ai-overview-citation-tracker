"""The Sheet as the store for real runs, with an in-memory stand-in for the gspread spreadsheet."""
import csv
import json
import logging

import gspread
import pytest

from tracker import cli
from tracker.checks.base import STATUS_FAILED, SerpResult
from tracker.output import CHECK_HEADERS, COST_HEADERS, LOOKER_HEADERS, PROMPT_HEADERS, SheetsWriter
from tracker.prompts import prompt_set_id
from tracker.report import load_sheet, real_checks
from tracker.report.data import load_runs
from tracker.cli import live_blog_rows as real_live_blog_rows  # before conftest stubs it


class FakeTab:
    def __init__(self, title, cols=26):
        self.title, self.values, self.input_options, self.cols = title, [], set(), cols

    def row_values(self, n):
        return list(self.values[n - 1]) if len(self.values) >= n else []

    def update(self, range_name, values, value_input_option=None):
        assert range_name == "A1"
        self.input_options.add(value_input_option)
        for i, row in enumerate(values):
            if i < len(self.values):
                self.values[i] = [str(v) for v in row]
            else:
                self.values.append([str(v) for v in row])

    def clear(self):
        self.values = []

    def append_rows(self, rows, value_input_option=None):
        self.input_options.add(value_input_option)
        self.values += [[str(v) for v in r] for r in rows]

    def get_all_values(self):
        return [list(r) for r in self.values]

    @property
    def col_count(self):
        return self.cols

    def add_cols(self, n):
        self.cols += n

    def batch_update(self, data, value_input_option=None):
        self.input_options.add(value_input_option)
        for d in data:
            first, last = d["range"].split(":")
            row = int(first[1:])
            start, end = ord(first[0]) - ord("A"), ord(last[0]) - ord("A")
            assert end < self.cols, f"{d['range']} is past the grid"
            cells = self.values[row - 1]
            cells += [""] * (end + 1 - len(cells))
            cells[start:end + 1] = [str(v) for v in d["values"][0]]


class FakeBook:
    def __init__(self):
        self.tabs = {}

    def worksheet(self, title):
        if title not in self.tabs:
            raise gspread.WorksheetNotFound(title)
        return self.tabs[title]

    def add_worksheet(self, title, rows, cols):
        self.tabs[title] = FakeTab(title, cols)
        return self.tabs[title]


def prompt_row(p, cluster="fde", status="active", source="gsc"):
    return [{"prompt": p, "cluster": cluster, "status": status, "source": source}.get(h, "") for h in PROMPT_HEADERS]


@pytest.fixture
def sheet(monkeypatch):
    store = SheetsWriter(book=FakeBook())
    monkeypatch.setattr(SheetsWriter, "from_env", classmethod(lambda cls: store))
    monkeypatch.setattr(cli, "sheets_configured", lambda: True)
    return store


def test_store_round_trip_is_raw():
    store = SheetsWriter(book=FakeBook())
    store.write_prompts([prompt_row("best fde course"), prompt_row("old one", status="dropped")])
    assert store.active_prompts() == [{"prompt": "best fde course", "cluster": "fde", "source": "gsc",
                                       "prompt set": "core", "prompt type": "buyer"}]
    row = ["2026-11-12", "06:30", "=1+1"] + [""] * (len(CHECK_HEADERS) - 3)
    store.append_checks([row])
    assert store.read_checks() == [row]  # dates, times and formula-like prompts come back as written
    assert store.book.tabs["Checks"].input_options == {"RAW"}
    assert store.read_blogs() is None and store.read_costs() == []
    store.write_blogs([["FDE Fees", "fde fees", "https://www.acmehub.example/acme/blog/fde-fees/"]])
    assert store.read_blogs() == [{"title": "FDE Fees", "primary_keyword": "fde fees",
                                   "url": "https://www.acmehub.example/acme/blog/fde-fees/", "seo_title": "",
                                   "cluster": ""}]


def test_older_checks_tab_reads_by_its_own_header_row():
    store = SheetsWriter(book=FakeBook())
    tab = store.book.add_worksheet("Checks", 10, 3)
    tab.values = [["date", "time", "prompt"], ["2026-11-10", "09:00", "a"]]
    assert store.read_check_records() == [{"date": "2026-11-10", "time": "09:00", "prompt": "a"}]


def test_check_reads_the_active_set_from_the_sheet_and_appends(sheet, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "must-not-be-read.json")
    monkeypatch.setattr(cli, "load_settings", lambda: {"max_serp_calls": 10, "devices": ["desktop"],
                                                      "cost_per_check_usd": {"fake": 0.004}})
    sheet.write_prompts([prompt_row("a"), prompt_row("b"), prompt_row("c", status="dropped")])
    assert cli.main(["--provider", "fake", "check"]) == 0
    assert cli.main(["--provider", "fake", "check"]) == 0
    checks = sheet.read_check_records()
    assert [r["prompt"] for r in checks] == ["a", "b", "a", "b"]
    assert {r["prompt set"] for r in checks} == {prompt_set_id(["a", "b"])}
    assert [r["command"] for r in sheet.read_costs()] == ["check", "check"]
    assert sheet.book.tabs["Summary"].values[0][0] == "cluster"
    assert not list(tmp_path.glob("dry-run-*"))  # nothing written as CSVs


def test_check_without_active_prompts_in_the_sheet_fails(sheet, caplog):
    assert cli.main(["--provider", "fake", "check"]) == 1
    assert "no active prompts in the Sheet" in caplog.text


def test_check_fails_when_every_check_failed(sheet, monkeypatch):
    sheet.write_prompts([prompt_row("a")])
    monkeypatch.setattr(cli, "run_checks", lambda prompts, provider, *a, **k: k["on_row"](
        cli.check_row(a[0], "a", "fde", SerpResult.failed("a", "HTTP 401"), None, device="desktop")))
    assert cli.main(["--provider", "fake", "check"]) == 5
    assert sheet.read_check_records()[0]["check status"] == STATUS_FAILED  # still recorded


def test_blogs_come_from_the_sheet_when_the_file_is_missing(sheet):
    sheet.write_blogs([["FDE Fees", "fde fees", "https://www.acmehub.example/acme/blog/fde-fees/"]])
    assert [b.title for b in cli.acme_blogs(sheet)] == ["FDE Fees"]
    assert cli.acme_blogs(None) == []


def test_report_reads_history_from_the_sheet(sheet, tmp_path):
    sheet.write_prompts([prompt_row("best fde course")])
    row = dict.fromkeys(CHECK_HEADERS, "")
    row.update({"date": "2026-11-12", "time": "06:30", "prompt": "best fde course", "cluster": "fde",
                "device": "desktop", "check status": "ok", "ai overview shown": "yes", "acme cited": "yes",
                "cited url": "https://www.acmehub.example/acme/blog/fde-fees/", "position": "2",
                "prompt set": prompt_set_id(["best fde course"])})
    sheet.append_checks([[row[h] for h in CHECK_HEADERS]])
    inputs = load_sheet(sheet)
    assert inputs.active == ["best fde course"] and len(inputs.checks) == 1
    out = tmp_path / "index.html"
    assert cli.main(["report", "--out", str(out)]) == 0
    data = json.loads(out.read_text().split('type="application/json">', 1)[1].split("</script>", 1)[0]
                      .replace("<\\/", "</"))
    assert data["kpis"]["checks"] == 1 and len(data["wins"]) == 1


def _csv(path, headers, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=headers)
        w.writeheader()
        w.writerows(rows)


def _check(prompt, time, pset=""):
    row = dict.fromkeys(CHECK_HEADERS, "")
    row.update({"date": "2026-11-10", "time": time, "prompt": prompt, "cluster": "fde", "device": "desktop",
                "check status": "no_aio", "ai overview shown": "no", "prompt set": pset})
    return row


def _runs(tmp_path):
    runs = tmp_path / "runs"
    prompts = [dict(zip(PROMPT_HEADERS, prompt_row(p))) for p in ("a", "b")]
    _csv(runs / "dry-run-20261110-080000/prompts.csv", PROMPT_HEADERS, prompts)
    _csv(runs / "dry-run-20261110-090000/checks.csv", CHECK_HEADERS, [_check("a", "09:00"), _check("b", "09:00")])
    _csv(runs / "dry-run-20261110-100000/checks.csv", CHECK_HEADERS, [_check("x", "10:00", "file:test.csv")])
    _csv(runs / "dry-run-20261110-110000/checks.csv", CHECK_HEADERS, [_check("zz", "11:00")])  # untagged, unknown set
    _csv(runs / "dry-run-20261110-120000/checks.csv", CHECK_HEADERS,
         [_check("a", "12:00", prompt_set_id(["a", "b"]))])
    _csv(runs / "cost_log.csv", COST_HEADERS, [dict(zip(COST_HEADERS, ["2026-11-10", "09:00", "check", "dataforseo",
                                                                      "desktop", "2", "2", "0.0080", "0.0080"]))])
    (runs / "active_prompts.json").write_text(json.dumps([{"prompt": p, "cluster": "fde", "source": "gsc"}
                                                          for p in ("a", "b")]))
    return runs


def test_real_checks_leave_out_test_runs_and_tag_untagged_runs(tmp_path):
    rows, excluded = real_checks(load_runs(_runs(tmp_path)))
    assert [(r["prompt"], r["time"]) for r in rows] == [("a", "09:00"), ("b", "09:00"), ("a", "12:00")]
    assert {r["prompt set"] for r in rows} == {prompt_set_id(["a", "b"])}
    assert len(excluded) == 2


def test_migrate_imports_once(sheet, tmp_path, monkeypatch):
    runs = _runs(tmp_path)
    assert cli.main(["migrate", "--runs", str(runs), "--dry-run"]) == 0
    assert sheet.book.tabs == {}  # a dry run writes nothing
    assert cli.main(["migrate", "--runs", str(runs), "--blogs", str(tmp_path / "missing.csv")]) == 0
    assert cli.main(["migrate", "--runs", str(runs), "--blogs", str(tmp_path / "missing.csv")]) == 0
    assert [r["prompt"] for r in sheet.active_prompts()] == ["a", "b"]
    assert len(sheet.read_check_records()) == 3 and len(sheet.read_costs()) == 1  # not doubled
    assert "Blogs" not in sheet.book.tabs


LEARNING_PATHS = "help me evaluate the best online learning paths for forward deployed engineering"
DEVOPS = "https://www.acmehub.example/acme/blog/forward-deployed-engineer-vs-devops-engineer/"
FEES = "https://www.acmehub.example/acme/blog/forward-deployed-engineer-course-fees-in-india/"


def _old_check(prompt, time, **cells):
    row = dict.fromkeys(CHECK_HEADERS[:20], "")  # written before columns U-W existed
    row.update({"date": "2026-11-11", "time": time, "prompt": prompt, "cluster": "fde", "device": "desktop",
                "check status": "ok", "ai overview shown": "yes", "acme cited": "no", "brand cited": "no",
                "competing domains": "fde.hub", "prompt set": "set-x"}, **cells)
    return [row[h] for h in CHECK_HEADERS[:20]]


def test_rematch_rebuilds_g_w_and_uncites_unverifiable_rows(sheet, tmp_path, load_fixture, monkeypatch):
    from tracker.config import Blog

    body = load_fixture("dataforseo/aio_fde_learning_paths_desktop.json")
    raw = tmp_path / "runs/raw-20261111-132658"
    raw.mkdir(parents=True)
    (raw / "desktop-000.json").write_text(json.dumps({"query": LEARNING_PATHS, "device": "desktop", "body": body}))
    # the same response with its hidden AcmePro link relabelled as a truncated AcmeHub title
    relabelled = json.loads(json.dumps(body))

    def relabel(node):
        if isinstance(node, dict):
            if node.get("source") == "AcmePro" and "google.com/goto" in str(node.get("url")):
                node.update(source="AcmeHub", title="Forward Deployed Engineer vs DevOps Engineer: The Real ...")
            for v in node.values():
                relabel(v)
        elif isinstance(node, list):
            for v in node:
                relabel(v)
    relabel(relabelled)
    (raw / "desktop-001.json").write_text(json.dumps({"query": "fde vs devops", "device": "desktop", "body": relabelled}))
    monkeypatch.setattr(cli, "acme_blogs", lambda store=None, path=None: [
        Blog("Forward Deployed Engineer vs DevOps Engineer: The Real Differences, and What Transfers", "x", DEVOPS, "fde")])

    tab = sheet.book.add_worksheet("Checks", 1000, 20)  # the real tab: 20 columns, A-T
    tab.values = [CHECK_HEADERS[:20],
                  _old_check(LEARNING_PATHS, "13:26"),
                  _old_check("fde vs devops", "13:26"),
                  _old_check("fde course fees", "18:15", **{"acme cited": "yes", "cited url": FEES, "position": "4",
                                                           "our pages": f"#4 [title] {FEES}", "acme match": "title"}),
                  _old_check("fde engineer course fee", "09:21", **{"acme cited": "yes", "cited url": FEES,
                                                                   "position": "3"})]
    before = [list(r) for r in tab.values]
    assert cli.main(["rematch", "--runs", str(tmp_path / "runs"), "--dry-run"]) == 0
    assert tab.values == before and tab.cols == 20  # a dry run writes nothing
    assert cli.main(["rematch", "--runs", str(tmp_path / "runs")]) == 0
    assert tab.cols >= 23 and tab.values[0] == CHECK_HEADERS  # U-W added after T
    rows = sheet.read_check_records()
    # A-F are never written, nor N check status, O error, P prompt set
    for old, new in zip(before[1:], tab.values[1:]):
        assert new[:6] == old[:6] and new[13:16] == old[13:16]
    lp, devops, fees, legacy = rows
    assert (lp["acme cited"], lp["match method"], lp["acme probable"]) == ("no", "domain_only", "no")
    assert "[domain_only] AcmePro page (URL hidden)" in lp["our pages"]  # the hidden AcmePro link, now recorded
    assert (lp["brand cited"], lp["brand url"], lp["brand position"]) == ("yes", "", "3")  # J-R agree with S
    assert lp["aio source title"].startswith("Forward Deployed Engineer Skills 2026")
    assert (devops["acme cited"], devops["cited url"], devops["match method"], devops["acme match"]) == (
        "yes", DEVOPS, "exact_title_prefix", "title")
    # no saved response and only a similarity match: can't be verified, so not cited (but probable)
    assert (fees["acme cited"], fees["cited url"], fees["position"], fees["acme match"]) == ("no", "", "", "")
    assert (fees["acme probable"], fees["match method"], fees["our pages"]) == ("yes", "fuzzy_title", f"#4 [title] {FEES}")
    # no saved response: what it recorded stays; U-W from it
    assert (legacy["acme cited"], legacy["match method"], legacy["acme probable"]) == ("yes", "exact_url", "no")


def test_actions_check_writes_match_method_and_aio_title_on_every_ok_row(sheet, tmp_path, monkeypatch):
    """The GitHub Actions step: `check --provider brightdata --device desktop --max-cost 0.40`, no --dry-run,
    redacted logs, blogs from the Sheet's Blogs tab (a runner has no data/private/)."""
    from tracker.checks.base import STATUS_NO_AIO, STATUS_OK, Reference
    from tracker.checks.fake import FakeProvider

    monkeypatch.setenv("TRACKER_REDACT_LOGS", "1")
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    sheet.write_prompts([prompt_row(p) for p in ("by prefix", "by url", "none of ours", "no aio")])
    sheet.write_blogs([["Forward Deployed Engineer vs DevOps Engineer: The Real Differences, and What Transfers",
                        "fde vs devops", DEVOPS, ""]])
    results = {
        "by prefix": SerpResult("by prefix", STATUS_OK, shown=True, references=[Reference(
            "https://www.acmehub.example", title="Forward Deployed Engineer vs DevOps Engineer: The Real ...",
            position=9, source="acmehub.example", url_hidden=True)]),
        "by url": SerpResult("by url", STATUS_OK, shown=True, references=[Reference(FEES, title="FDE Fees", position=4)]),
        "none of ours": SerpResult("none of ours", STATUS_OK, shown=True,
                                   references=[Reference("https://fde.hub/x", title="FDE Hub", position=1)]),
        "no aio": SerpResult("no aio", STATUS_NO_AIO)}

    def provider(name, budget=None, device="desktop"):
        fake = FakeProvider(results, budget=budget, device=device)
        fake.name = name
        return fake
    monkeypatch.setattr(cli, "get_provider", provider)
    assert cli.main(["check", "--provider", "brightdata", "--device", "desktop", "--max-cost", "0.40"]) == 0
    assert sheet.book.tabs["Checks"].values[0] == CHECK_HEADERS  # A-X, U-X after T
    rows = {r["prompt"]: r for r in sheet.read_check_records()}
    ok = [r for r in rows.values() if r["check status"] == "ok"]
    assert len(ok) == 3 and all(r["match method"] for r in ok)  # V on every ok check
    p, u, n = rows["by prefix"], rows["by url"], rows["none of ours"]
    assert (p["acme cited"], p["match method"], p["aio source title"]) == (
        "yes", "exact_title_prefix", "Forward Deployed Engineer vs DevOps Engineer: The Real ...")
    assert (u["acme cited"], u["match method"], u["aio source title"]) == ("yes", "exact_url", "FDE Fees")
    assert (n["match method"], n["aio source title"], n["acme probable"]) == ("none", "", "no")
    assert rows["no aio"]["match method"] == ""  # no sources, nothing to match
    assert {r["provider"] for r in rows.values()} == {"brightdata"}


def test_curate_appends_a_prompt_file_as_candidates(sheet, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    sheet.write_prompts([prompt_row("best fde course")])
    path = tmp_path / "core.csv"
    _csv(path, ["prompt", "cluster", "intent", "source", "brand_tag", "gsc_impressions_3m", "our_avg_position",
                "status"],
         [{"prompt": "AI operations course fees", "cluster": "aiops", "intent": "fees", "source": "gsc",
           "gsc_impressions_3m": "40", "our_avg_position": "8.1", "status": "candidate"},
          {"prompt": "best fde course", "cluster": "fde", "intent": "best", "source": "gsc"},  # already there
          {"prompt": "robotics course", "cluster": "robotics", "intent": "course"}])  # not in programs.yaml
    assert cli.main(["curate", str(path), "--no-probe"]) == 0
    rows = sheet.read_prompts()
    assert [r["prompt"] for r in rows] == ["best fde course", "ai operations course fees"]
    new = rows[1]
    assert (new["status"], new["prompt set"], new["cluster"], new["intent"]) == ("candidate", "core", "aiops", "fees")
    assert new["source inputs"] == "gsc: ai operations course fees (40 impr); our avg position 8.1"
    assert [p["prompt"] for p in json.loads((tmp_path / "active.json").read_text())] == ["best fde course"]
    topics = tmp_path / "topics.csv"
    _csv(topics, ["cluster", "blog_slug", "top_query", "impressions_3m", "our_avg_position"],
         [{"cluster": "Quantum Computing", "blog_slug": "surface-codes", "top_query": "surface code",
           "impressions_3m": "1061", "our_avg_position": "9.2"}])
    assert cli.main(["curate", str(topics), "--set", "topic_pool", "--no-probe"]) == 0
    topic = sheet.read_prompts()[-1]
    assert (topic["prompt"], topic["cluster"], topic["intent"], topic["prompt set"]) == (
        "surface code", "quantum", "topic", "topic_pool")


def test_curate_listicles_tags_the_blog_skips_near_duplicates_and_is_checked_by_default(sheet, tmp_path, monkeypatch,
                                                                                         caplog):
    caplog.set_level("INFO")
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    sheet.write_prompts([prompt_row("best ai product management course in india", cluster="aipm")])
    path = tmp_path / "listicle_prompts.csv"
    url = "https://www.acmehub.example/acme/blog/best-quantum-computing-courses/"
    _csv(path, ["prompt", "cluster", "blog_url", "slug", "primary_keyword"],
         [{"prompt": "best quantum computing courses in india", "cluster": "quantum", "blog_url": url,
           "slug": "best-quantum-computing-courses", "primary_keyword": "quantum computing course"},
          {"prompt": "best ai product management courses in india", "cluster": "aipm",  # near-duplicate
           "blog_url": "https://www.acmehub.example/acme/blog/ai-pm-courses/"}])
    assert cli.main(["curate", str(path), "--set", "listicles", "--no-probe"]) == 0
    rows = sheet.read_prompts()
    assert [r["prompt"] for r in rows] == ["best ai product management course in india",
                                           "best quantum computing courses in india"]
    new = rows[1]
    assert (new["prompt set"], new["cluster"], new["source"], new["prompt type"]) == (
        "listicles", "quantum", "listicle", "buyer")
    assert new["source inputs"] == (f"blog: best-quantum-computing-courses; blog url: {url}; "
                                    "primary keyword: quantum computing course")
    assert "1 new, 0 already in the Prompts tab, 1 near-duplicates of a tracked prompt" in caplog.text
    assert "credit cost: 0 probes x 2 = about 0 Bright Data credits now" in caplog.text
    assert "then up to 1 checks x 2 = about 2 credits per scheduled check run" in caplog.text
    # once active, the default check (check_sets) includes it, tagged as its set
    sheet.write_prompts([[dict(r, status="active").get(h, "") for h in PROMPT_HEADERS] for r in sheet.read_prompts()])
    assert cli.main(["--provider", "fake", "check"]) == 0
    assert {(c["prompt"], c["prompt set"]) for c in sheet.read_check_records()} >= {
        ("best quantum computing courses in india", "listicles")}
    i = LOOKER_HEADERS.index("set group")
    assert "listicles" in {r[i] for r in sheet.book.tabs["LookerData"].values[1:]}
    # --keep: a different search despite the wording
    assert cli.main(["curate", str(path), "--set", "listicles", "--no-probe",
                     "--keep", "Best AI product management courses in India"]) == 0
    assert sheet.read_prompts()[-1]["prompt"] == "best ai product management courses in india"



def test_classify_funnel_labels_every_prompt_and_a_typed_override_wins(sheet, tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    overridden = dict(zip(PROMPT_HEADERS, prompt_row("what is rag")), **{"funnel override": "mofu"})
    sheet.write_prompts([prompt_row("acmepro fde course fees"), prompt_row("fde salary in india", status="dropped"),
                         [overridden.get(h, "") for h in PROMPT_HEADERS]])
    sheet.append_checks([check_record("what is rag")])
    checks = [list(r) for r in sheet.book.tabs["Checks"].values]
    assert cli.main(["classify-funnel", "--dry-run"]) == 0
    assert {r["funnel"] for r in sheet.read_prompts()} == {""}  # dry run: nothing written
    assert cli.main(["classify-funnel"]) == 0
    got = [(r["prompt"], r["status"], r["funnel"], r["funnel rule"], r["funnel override"]) for r in sheet.read_prompts()]
    assert got == [("acmepro fde course fees", "active", "BOFU", "B3 provider + edu/buy word", ""),
                   ("fde salary in india", "dropped", "MOFU", "M1 career/job/salary word", ""),
                   ("what is rag", "active", "MOFU", "override", "mofu")]
    assert sheet.book.tabs["Checks"].values == checks  # labels only: check history untouched
    i = LOOKER_HEADERS.index("funnel")
    assert [r[i] for r in sheet.book.tabs["LookerData"].values[1:]] == ["MOFU"]
    assert "Prompts tab: 3 prompts by funnel stage (1 set by funnel override)" in caplog.text
    assert "BOFU    1   (1 active)" in caplog.text and "TOFU    0   (0 active)" in caplog.text



def test_classify_brand_labels_every_prompt_and_a_typed_override_wins(sheet, tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    overridden = dict(zip(PROMPT_HEADERS, prompt_row("upgrad alternatives")), **{"brand override": "Non-branded"})
    sheet.write_prompts([prompt_row("acmepro fde course fees"), prompt_row("metro tech fde course", status="dropped"),
                         [overridden.get(h, "") for h in PROMPT_HEADERS], prompt_row("what is rag")])
    sheet.append_checks([check_record("metro tech fde course")])
    checks = [list(r) for r in sheet.book.tabs["Checks"].values]
    assert cli.main(["classify-brand"]) == 0
    assert [(r["prompt"], r["brand"]) for r in sheet.read_prompts()] == [
        ("acmepro fde course fees", "own"), ("metro tech fde course", "partner"),
        ("upgrad alternatives", "non-branded"), ("what is rag", "non-branded")]
    assert sheet.read_prompts()[2]["brand override"] == "Non-branded"  # kept across the rewrite
    assert sheet.book.tabs["Checks"].values == checks  # labels only: check history untouched
    i = LOOKER_HEADERS.index("brand")
    assert [r[i] for r in sheet.book.tabs["LookerData"].values[1:]] == ["partner"]
    assert "Prompts tab: 4 prompts by brand (1 set by brand override)" in caplog.text
    assert "non-branded    2   (2 active)" in caplog.text and "competitor     0   (0 active)" in caplog.text

def test_a_curated_prompt_is_classified_as_it_is_added(sheet, tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    path = tmp_path / "core.csv"
    _csv(path, ["prompt", "cluster"], [{"prompt": "how does rag work", "cluster": "genai"}])
    assert cli.main(["curate", str(path), "--set", "core", "--no-probe"]) == 0
    r = sheet.read_prompts()[0]
    assert (r["funnel"], r["funnel rule"]) == ("TOFU", "T1 definition / how-to / concept marker")
    assert "new prompts: 1 prompts by funnel stage" in caplog.text

def test_curate_probes_new_prompts_and_reprobe_retries_no_aio_monthly(sheet, tmp_path, monkeypatch, caplog):
    from datetime import date, timedelta
    from tracker.checks.base import Reference, SerpResult, STATUS_OK
    from tracker.checks.fake import FakeProvider
    caplog.set_level("INFO")
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    shown = {"ai operations course fees": SerpResult("x", STATUS_OK, shown=True,
                                                     references=[Reference("https://a.com", position=1)])}
    provider = {}
    monkeypatch.setattr(cli, "get_provider", lambda name, budget=None, device="desktop": provider.setdefault(
        "p", FakeProvider(shown, budget=budget, device=device)))
    path = tmp_path / "core.csv"
    _csv(path, ["prompt", "cluster", "intent"], [{"prompt": "ai operations course fees", "cluster": "aiops"},
                                                 {"prompt": "quantum computing course", "cluster": "quantum"}])
    assert cli.main(["curate", str(path)]) == 0
    rows = {r["prompt"]: r for r in sheet.read_prompts()}
    assert (rows["ai operations course fees"]["status"], rows["quantum computing course"]["status"]) == (
        "active", "inactive")
    assert rows["quantum computing course"]["reason"] == "no_aio"
    assert rows["quantum computing course"]["last probed"] == date.today().isoformat()
    assert [p["prompt"] for p in json.loads((tmp_path / "active.json").read_text())] == ["ai operations course fees"]
    assert "aiops        active 1" in caplog.text and "quantum      inactive 1" in caplog.text
    assert [c["command"] for c in sheet.read_costs()] == ["curate"]
    # reprobe: nothing due until four weeks after the last probe
    provider.clear()
    assert cli.main(["reprobe"]) == 0 and "0 prompts due" in caplog.text
    recs = sheet.read_prompts()
    for r in recs:
        if r["prompt"] == "quantum computing course":
            r["last probed"] = (date.today() - timedelta(days=30)).isoformat()
    sheet.write_prompts([[r.get(h, "") for h in PROMPT_HEADERS] for r in recs])
    shown["quantum computing course"] = shown["ai operations course fees"]
    assert cli.main(["reprobe"]) == 0
    assert {r["prompt"]: r["status"] for r in sheet.read_prompts()}["quantum computing course"] == "active"


def test_check_writes_the_prompt_type_in_column_y(sheet, monkeypatch):
    assert CHECK_HEADERS.index("prompt type") == 24  # Y, after provider in X; A-X unchanged
    assert CHECK_HEADERS[:24][-1] == "provider"
    topic = [{"prompt": "surface code", "cluster": "quantum", "status": "active", "intent": "topic",
              "prompt set": "topic_pool"}.get(h, "") for h in PROMPT_HEADERS]
    sheet.write_prompts([prompt_row("best fde course"), topic])
    assert cli.main(["--provider", "fake", "check"]) == 0
    assert {r["prompt"]: r["prompt type"] for r in sheet.read_check_records()} == {
        "best fde course": "buyer", "surface code": "topic"}


def test_discovery_checks_are_tagged_and_kept_out_of_the_headline(sheet, monkeypatch):
    disc = [{"prompt": "ai operations jobs", "cluster": "aiops", "status": "active", "prompt set": "discovery"}.get(h, "")
            for h in PROMPT_HEADERS]
    topic = [{"prompt": "surface code", "cluster": "quantum", "status": "active", "intent": "topic",
              "prompt set": "topic_pool"}.get(h, "") for h in PROMPT_HEADERS]
    sheet.write_prompts([prompt_row("best fde course"), disc, topic])
    assert cli.main(["--provider", "fake", "check", "--sets", "core,topic_pool,discovery"]) == 0
    tags = {r["prompt"]: r["prompt set"] for r in sheet.read_check_records()}
    assert tags == {"best fde course": prompt_set_id(["best fde course"]), "ai operations jobs": "discovery",
                    "surface code": "topic_pool"}
    summary = sheet.book.tabs["Summary"].values
    assert "aiops" not in {r[0] for r in summary}  # the Summary tab leaves discovery out
    assert load_sheet(sheet).active == ["best fde course", "surface code"]


def test_refresh_topics_takes_each_blogs_top_query_and_retires_stale_topics(sheet, tmp_path, monkeypatch):
    from datetime import date, timedelta
    from tracker.checks.base import Reference, SerpResult, STATUS_OK
    from tracker.checks.fake import FakeProvider
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    blogs = tmp_path / "blogs.csv"
    _csv(blogs, ["title", "primary_keyword", "url", "cluster"],
         [{"title": "Surface Codes", "url": "https://www.acmehub.example/acme/blog/surface-codes/",
           "cluster": "Quantum Computing"},
          {"title": "Hub Ops", "url": "https://www.acmehub.example/acme/blog/hub-operations/",
           "cluster": "AI Operations"},
          {"title": "Qubits", "url": "https://www.acmehub.example/acme/blog/qubits/", "cluster": "Quantum Computing"},
          {"title": "QAOA", "url": "https://www.acmehub.example/acme/blog/qaoa/", "cluster": "Quantum Computing"}])
    base = "https://www.acmehub.example/acme/blog/"
    gsc = tmp_path / "gsc_pages.csv"
    _csv(gsc, ["query", "page", "impressions", "position"], [
        {"query": "surface code", "page": base + "surface-codes/", "impressions": "1061", "position": "9.2"},
        {"query": "surface code explained", "page": base + "surface-codes/", "impressions": "300", "position": "5"},
        {"query": "acme hub operations", "page": base + "hub-operations/", "impressions": "900", "position": "2"},
        {"query": "hub operations", "page": base + "hub-operations/", "impressions": "500", "position": "18"},
        {"query": "hub operations meaning", "page": base + "hub-operations/", "impressions": "9", "position": "3"},
        {"query": "best fde course", "page": base + "hub-operations/", "impressions": "40", "position": "4"},
        {"query": "hub operations after:2026-10-15", "page": base + "hub-operations/", "impressions": "90", "position": "4"},
        {"query": "what is a qubit", "page": base + "qubits/", "impressions": "800", "position": "3"},
        {"query": "qaoa algorithm", "page": base + "qaoa/", "impressions": "400", "position": "6"}])
    old = (date.today() - timedelta(days=70)).isoformat()
    stale = [{"prompt": "tpm examples", "cluster": "aiops", "status": "active", "intent": "topic",
              "prompt set": "topic_pool", "added": old}.get(h, "") for h in PROMPT_HEADERS]
    in_pool = [{"prompt": "surface codes", "cluster": "quantum", "status": "inactive", "prompt set": "topic_pool",
                "source inputs": "blog: surface-codes"}.get(h, "") for h in PROMPT_HEADERS]
    retired = [{"prompt": "qaoa", "cluster": "quantum", "status": "retired", "prompt set": "topic_pool",
                "source inputs": "blog: qaoa"}.get(h, "") for h in PROMPT_HEADERS]
    sheet.write_prompts([prompt_row("best fde course"), stale, in_pool, retired])
    shown = {"surface code": SerpResult("x", STATUS_OK, shown=True, references=[Reference("https://a.com", position=1)])}
    monkeypatch.setattr(cli, "get_provider", lambda name, budget=None, device="desktop": FakeProvider(
        shown, budget=budget, device=device))
    assert cli.main(["refresh-topics", "--gsc", str(gsc), "--blogs", str(blogs)]) == 0
    rows = {r["prompt"]: r for r in sheet.read_prompts()}
    # branded, position > 15, < 10 impressions and core prompts are left out: one topic, the top query. Only
    # blogs in the pool are refreshed: qubits (new) is left to refresh-topic-pool, qaoa (retired) stays out
    assert set(rows) == {"best fde course", "tpm examples", "surface codes", "qaoa", "surface code"}
    assert (rows["surface code"]["status"], rows["surface code"]["prompt set"], rows["surface code"]["prompt type"]) == (
        "active", "topic_pool", "topic")
    assert rows["tpm examples"]["status"] == "retired"
    plain = tmp_path / "plain.csv"
    plain.write_text("Top queries,Clicks,Impressions,CTR,Position\nsurface code,1,10,1%,3\n")
    assert cli.main(["refresh-topics", "--gsc", str(plain), "--blogs", str(blogs)]) == 2


def test_check_runs_the_discovery_pool_only_when_asked(sheet):
    disc = [{"prompt": "ai operations jobs", "cluster": "aiops", "status": "active", "prompt set": "discovery"}.get(h, "")
            for h in PROMPT_HEADERS]
    sheet.write_prompts([disc, prompt_row("best fde course")])
    assert cli.main(["--provider", "fake", "check"]) == 0
    assert [r["prompt"] for r in sheet.read_check_records()] == ["best fde course"]
    assert cli.main(["--provider", "fake", "check", "--sets", "core,topic_pool,discovery"]) == 0
    assert [r["prompt"] for r in sheet.read_check_records()][1:] == ["best fde course", "ai operations jobs"]


def test_check_cluster_runs_only_that_clusters_core_and_topic_prompts(sheet, caplog):
    caplog.set_level(logging.INFO)
    topic = [{"prompt": "fde meaning", "cluster": "fde", "status": "active", "prompt set": "topic_pool"}.get(h, "")
             for h in PROMPT_HEADERS]
    sheet.write_prompts([prompt_row("best fde course"), prompt_row("best genai course", cluster="genai"), topic])
    assert cli.main(["--provider", "fake", "check", "--cluster", "fde"]) == 0
    assert [r["prompt"] for r in sheet.read_check_records()] == ["best fde course", "fde meaning"]
    # the same set tag as a full run
    assert sheet.read_check_records()[0]["prompt set"] == prompt_set_id(["best fde course", "best genai course"])
    assert "cluster fde: 2 prompts (core 1, topic_pool 1)" in caplog.text
    assert [r[2] for r in sheet.book.tabs["LookerData"].values[1:]] == ["best fde course", "fde meaning"]
    assert cli.main(["--provider", "fake", "check", "--cluster", "nope"]) == 2


def check_record(prompt, **kw):
    r = dict.fromkeys(CHECK_HEADERS, "")
    r.update({"date": "2026-11-16", "time": "06:30", "prompt": prompt, "cluster": "fde", "device": "desktop",
              "check status": "ok", "ai overview shown": "yes", "prompt set": "abc123"})
    r.update(kw)
    return [r[h] for h in CHECK_HEADERS]


def test_rebuild_looker_writes_plain_values_like_the_looker_formulas(sheet, caplog):
    caplog.set_level(logging.INFO)
    blog = "https://www.acmehub.example/acme/blog/fde-fees/"
    sheet.write_prompts([prompt_row("FDE fees?"), prompt_row("best fde course"),
                         [{"prompt": "fde salary", "status": "active", "prompt set": "core", "added": "2026-11-14"}
                          .get(h, "") for h in PROMPT_HEADERS], prompt_row("old one", status="dropped")])
    sheet.append_checks([
        check_record("FDE  fees?", **{"acme cited": "yes", "cited url": blog, "position": "2",
                                      "aio source title": "FDE Fees", "provider": "brightdata",
                                      "our pages": f"#5 https://acmehub.example/fde/ | #2 {blog} | "
                                                   f"#3 https://www.acmepro.example/fde/ | #6 [domain_only] AcmeHub "
                                                   f"page (URL hidden) | #7 {blog}?utm_source=x"}),
        check_record("best fde course", **{"acme probable": "yes", "match method": "fuzzy_title",
                                           "aio source title": "Best FDE Courses"}),
        check_record("fde salary", **{"brand url": "https://www.acmehub.example/fde/", "brand position": "4",
                                      "prompt set": "topic_pool", "prompt type": "topic"}),
        check_record("fde salary", **{"our pages": "#3 [domain_only] AcmePro page (URL hidden)",
                                      "prompt set": "discovery"}),
        check_record("old one", **{"competing domains": "a.com"}),
        check_record("best fde course", **{"check status": "no_aio", "ai overview shown": "no",
                                           "prompt set": "file:x.csv"}),
        check_record("old one", **{"check status": "failed", "ai overview shown": ""}),
        check_record("old one", **{"check status": "incomplete"}),
    ])
    sheet.book.add_worksheet("Looker", 1000, 24).values = [["run"], ["2026-11-16 06:30"] + [""] * 9 + ["1"]]
    assert cli.main(["rebuild-looker"]) == 0
    tab = sheet.book.tabs["LookerData"]
    assert tab.values[0] == LOOKER_HEADERS and tab.input_options == {"RAW"}
    rows = [dict(zip(tab.values[0], r)) for r in tab.values[1:]]
    assert len(rows) == 8 and len(tab.values[0]) == 34
    cited, probable, ib, acmepro, not_cited, test, failed, incomplete = rows
    assert cited["run"] == "2026-11-16 06:30" and cited["prompt key"] == "fde fees"
    assert (cited["active prompt"], cited["original 38"], cited["blog cited"], cited["acme or hub cited"]) == \
        ("1", "1", "1", "1")
    assert (cited["our cited page"], cited["our position"], cited["cited date"]) == (blog, "2", "2026-11-16")
    assert (cited["blog slug"], cited["cited title"], cited["cited flag"]) == ("fde-fees", "FDE Fees", "cited")
    assert (cited["provider"], cited["set group"], cited["prompt type"]) == ("brightdata", "core", "buyer")
    assert (probable["probable blog"], probable["match method"], probable["provider"]) == ("1", "fuzzy_title",
                                                                                          "dataforseo")
    assert (probable["cited flag"], probable["cited title"], probable["our cited page"]) == ("probable",
                                                                                            "Best FDE Courses", "")
    assert (ib["acme or hub cited"], ib["our cited page"], ib["our position"], ib["blog slug"]) == \
        ("1", "https://www.acmehub.example/fde/", "4", "fde")
    assert (ib["original 38"], ib["set group"], ib["prompt type"], ib["cited flag"]) == ("0", "topic pool", "topic",
                                                                                       "brand only")
    assert (acmepro["acmepro cited"], acmepro["acme or hub cited"], acmepro["cited flag"]) == ("1", "0", "acmepro only")
    assert (not_cited["active prompt"], not_cited["cited flag"], not_cited["cited date"]) == ("0", "not cited", "")
    assert (test["active prompt"], test["set group"], test["answered"], test["aio with sources"],
            test["cited flag"]) == ("0", "test", "1", "0", "no AIO")
    assert (failed["answered"], failed["cited flag"], incomplete["cited flag"]) == ("0", "check failed",
                                                                                "check failed")
    assert probable["blog slug"] == ""
    assert (cited["our pages count"], cited["all our pages"]) == ("3", f"{blog}, https://acmehub.example/fde/")
    assert (ib["our pages count"], ib["all our pages"]) == ("1", "https://www.acmehub.example/fde/")
    assert (acmepro["our pages count"], acmepro["all our pages"], probable["our pages count"]) == ("0", "", "0")
    # per prompt key: "fde salary" cited an AcmeHub page once (the hub row), on both its rows
    assert [(r["prompt top page url"], r["prompt top page slug"], r["prompt pages cited"]) for r in (ib, acmepro)] == \
        [("https://www.acmehub.example/fde/", "fde", "fde (×1)")] * 2
    assert (cited["prompt top page slug"], probable["prompt top page url"], probable["prompt pages cited"]) == \
        ("fde-fees", "", "")
    assert sheet.book.tabs["Looker"].values[1][10] == "1"  # read-only
    assert "LookerData: 8 rows; blog cited 1, acme or hub cited 2, probable blog 1" in caplog.text
    assert "differ on: rows, blog cited, acme or hub cited, probable blog" in caplog.text

    sheet.append_checks([check_record("best fde course")])
    assert cli.main(["rebuild-looker"]) == 0
    assert len(sheet.book.tabs["LookerData"].values) == 10  # a full rewrite, not an append


def test_prompt_top_page_is_the_most_cited_then_the_most_recent():
    from tracker.output import looker_rows
    a, b = ("https://www.acmehub.example/acme/blog/" + s for s in ("a/", "b/"))
    rec = lambda day, url: dict(zip(CHECK_HEADERS, check_record("FDE fees", **{  # noqa: E731
        "date": day, "acme cited": "yes", "cited url": url, "position": "1"})))
    rows = looker_rows([rec("2026-11-01", a), rec("2026-11-02", b), rec("2026-11-03", a + "?utm_source=x"),
                        rec("2026-11-04", b), dict(zip(CHECK_HEADERS, check_record("fde fees.")))], [])
    i = LOOKER_HEADERS.index("prompt top page url")
    assert {tuple(r[i:i + 3]) for r in rows} == {(b, "b", "b (×2) · a (×2)")}  # a tie: b was cited last
    rows = looker_rows([rec("2026-11-01", a), rec("2026-11-02", b), rec("2026-11-03", a)], [])
    assert rows[1][i:i + 3] == [a, "a", "a (×2) · b (×1)"]


def test_check_rebuilds_looker_data(sheet):
    sheet.write_prompts([prompt_row("a"), prompt_row("b")])
    assert cli.main(["--provider", "fake", "check"]) == 0
    assert [r[2] for r in sheet.book.tabs["LookerData"].values[1:]] == ["a", "b"]


class FakeResponse:
    def __init__(self, data, pages=1):
        self.data, self.headers = data, {"X-WP-TotalPages": str(pages)}

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


def test_wordpress_blog_rows_page_through_posts_and_map_categories():
    from tracker.config.wordpress import blog_rows
    calls = []

    def get(url, params, timeout, headers):
        calls.append((url.rsplit("/", 1)[-1], params.get("page")))
        if url.endswith("/categories"):
            return FakeResponse([{"id": 6, "name": "Quantum Computing"}, {"id": 20, "name": "Artificial Intelligence"}])
        post = {1: {"link": "https://www.acmehub.example/acme/blog/qec/", "categories": [20, 6],
                    "title": {"rendered": "Qubits &amp; Error <em>Correction</em>"},
                    "yoast_head_json": {"title": "QEC &#8211; Explained"}},
                2: {"link": "https://www.acmehub.example/acme/blog/ai/", "categories": [20],
                    "title": {"rendered": "AI"}}}[params["page"]]
        return FakeResponse([post], pages=2)

    rows = blog_rows("https://example.com/wp-json/wp/v2/", lambda label: label == "Quantum Computing", get=get)
    assert rows == [{"title": "Qubits & Error Correction", "url": "https://www.acmehub.example/acme/blog/qec/",
                     "seo_title": "QEC – Explained", "cluster": "Quantum Computing"},
                    {"title": "AI", "url": "https://www.acmehub.example/acme/blog/ai/", "seo_title": "",
                     "cluster": ""}]
    assert calls == [("categories", None), ("posts", 1), ("posts", 2)]


def test_blogs_come_from_wordpress_merged_with_the_file(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    base = "https://www.acmehub.example/acme/blog/"
    blogs = tmp_path / "blogs.csv"
    _csv(blogs, ["title", "primary_keyword", "url", "cluster", "seo_title"],
         [{"title": "Old Title", "primary_keyword": "surface code", "url": base + "surface-codes/",
           "cluster": "Quantum Computing", "seo_title": "Old SEO"},
          {"title": "Gone", "primary_keyword": "gone", "url": base + "gone/", "cluster": "GenAI"}])
    monkeypatch.setattr(cli, "live_blog_rows", lambda settings: [
        {"title": "Surface Codes", "url": "https://acmehub.example/acme/blog/surface-codes", "seo_title": "",
         "cluster": "Generative AI"},
        {"title": "New Post", "url": base + "new-post/", "seo_title": "New SEO", "cluster": "AI Powered Marketing"}])
    got = {b.url: b for b in cli.acme_blogs(path=blogs, settings={})}
    surface = got["https://acmehub.example/acme/blog/surface-codes"]
    # the file keeps its keyword and editorial cluster; the title is the live one
    assert (surface.title, surface.primary_keyword, surface.cluster, surface.seo_title) == (
        "Surface Codes", "surface code", "quantum", "Old SEO")
    assert (got[base + "new-post/"].cluster, got[base + "new-post/"].seo_title) == ("aimarketing", "New SEO")
    assert got[base + "gone/"].primary_keyword == "gone"  # no longer on WordPress: kept
    assert "blogs: 2 from WordPress (1 also in" in caplog.text and "1 new); 1 only in the file, kept" in caplog.text
    monkeypatch.setattr(cli, "live_blog_rows", lambda settings: None)  # the fetch failed: the file alone
    assert [b.title for b in cli.acme_blogs(path=blogs, settings={})] == ["Old Title", "Gone"]


def test_live_blog_rows_fall_back_when_the_fetch_fails(monkeypatch, caplog):
    def boom(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(cli, "blog_rows", boom)
    assert real_live_blog_rows({"blog_source": {"wordpress_api": "https://example.com/wp-json/wp/v2"}}) is None
    assert "WordPress blog list not fetched (OSError: connection refused)" in caplog.text
    assert real_live_blog_rows({}) is None  # not configured: no request


def test_refresh_topic_pool_skips_until_search_console_access_is_set_up(sheet, monkeypatch, caplog):
    from tracker.prompts import topics
    assert cli.main(["refresh-topic-pool"]) == 0
    assert "Search Console access isn't set up yet" in caplog.text
    monkeypatch.setenv("GSC_SITE_URL", "https://www.acmehub.example/acme/blog/")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", "{}")

    class Denied(Exception):
        resp = type("Resp", (), {"status": 403})()
    monkeypatch.setattr(topics, "gsc_rows_from_api", lambda *a, **k: (_ for _ in ()).throw(Denied("forbidden")))
    assert cli.main(["refresh-topic-pool"]) == 0
    assert "can't read Search Console for https://www.acmehub.example/acme/blog/ (HTTP 403)" in caplog.text
    assert sheet.read_prompts() == []


def test_refresh_topic_pool_adds_new_blogs_best_query_capped(sheet, tmp_path, monkeypatch, caplog):
    from datetime import date
    from tracker.checks.base import Reference, SerpResult, STATUS_OK
    from tracker.checks.fake import FakeProvider
    from tracker.prompts import topics
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    monkeypatch.setattr(cli, "load_settings", lambda: {"max_serp_calls": 10, "topic_pool_new_per_run": 2,
                                                      "brightdata_credits": {"per_prompt": 1.5}})
    monkeypatch.setenv("GSC_SITE_URL", "https://www.acmehub.example/acme/blog/")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", "{}")
    base = "https://www.acmehub.example/acme/blog/"
    slugs = ["surface-codes", "qubits", "qaoa", "fde-course", "in-pool"]
    _csv(tmp_path / "blogs.csv", ["title", "primary_keyword", "url", "cluster"],
         [{"title": s, "url": base + s + "/", "cluster": "Quantum Computing"} for s in slugs])
    monkeypatch.setattr(cli, "DEFAULT_BLOGS", tmp_path / "blogs.csv")
    windows = []

    def gsc(site, sa, days=90):
        windows.append(days)
        return [{"query": q, "page": base + s + "/", "impressions": n, "position": p} for q, s, n, p in [
            ("surface code", "surface-codes", 900, 4.0), ("what is a qubit", "qubits", 500, 8.0),
            ("qaoa algorithm", "qaoa", 300, 12.0), ("best fde courses", "fde-course", 800, 3.0),
            ("in pool query", "in-pool", 700, 2.0)]]
    monkeypatch.setattr(topics, "gsc_rows_from_api", gsc)
    pooled = [{"prompt": "old topic", "cluster": "quantum", "status": "retired", "prompt set": "topic_pool",
               "source inputs": "blog: in-pool; gsc: old topic (50 impr)"}.get(h, "") for h in PROMPT_HEADERS]
    sheet.write_prompts([prompt_row("best fde course"), pooled])
    assert cli.main(["refresh-topic-pool", "--dry-run"]) == 0
    assert "credit cost: 2 probes x 1.5 = about 3 Bright Data credits" in caplog.text
    assert "4 blogs not in the topic pool yet; 4 have a query that qualifies: 2 new (cap 2), 1 over the cap, 1 left " \
           "out as near-duplicates of a core prompt" in caplog.text
    assert len(sheet.read_prompts()) == 2 and windows == [28]
    shown = {"surface code": SerpResult("x", STATUS_OK, shown=True, references=[Reference("https://a.com", position=1)])}
    monkeypatch.setattr(cli, "get_provider", lambda name, budget=None, device="desktop": FakeProvider(
        shown, budget=budget, device=device))
    assert cli.main(["refresh-topic-pool"]) == 0
    rows = {r["prompt"]: r for r in sheet.read_prompts()}
    assert set(rows) == {"best fde course", "old topic", "surface code", "what is a qubit"}
    assert [(rows[p]["status"], rows[p]["prompt set"], rows[p]["added"]) for p in ("surface code", "what is a qubit")] == [
        ("active", "topic_pool", date.today().isoformat()), ("inactive", "topic_pool", date.today().isoformat())]
