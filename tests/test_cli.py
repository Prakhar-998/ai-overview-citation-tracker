import pytest
import csv
import json
from datetime import datetime
from pathlib import Path

from tracker import cli
from tracker.checks.base import (CallBudget, OrganicResult, Reference, SerpResult, STATUS_INCOMPLETE,
                                 STATUS_NO_AIO, STATUS_OK)
from tracker.checks.base import SerpProvider
from tracker.checks.fake import FakeProvider
from tracker.output import CHECK_HEADERS, COST_HEADERS

V = "https://www.acmehub.example/acme/blog/x/"


@pytest.fixture(autouse=True)
def unfrozen(request, monkeypatch):
    """select's mechanics are tested on fde and genai, so they are unfrozen here, except in tests
    marked `frozen`, which test the frozen core set itself."""
    if "frozen" in request.keywords:
        return
    real = cli.load_clusters

    def load(*a, **k):
        clusters = real(*a, **k)
        for c in clusters:
            c.frozen = False
        return clusters
    monkeypatch.setattr(cli, "load_clusters", load)


def test_run_checks_stops_at_budget(tmp_path):
    provider = FakeProvider({"a": SerpResult("a", STATUS_OK, shown=True, references=[Reference(V, position=1)],
                                             raw={"k": 1})}, budget=CallBudget(2))
    prompts = [{"prompt": q, "cluster": "genai"} for q in ("a", "b", "c")]
    rows = cli.run_checks(prompts, provider, datetime(2026, 11, 5, 18, 0), raw_dir=tmp_path)
    assert len(rows) == 2
    first = dict(zip(CHECK_HEADERS, rows[0]))
    assert first["acme cited"] == "yes" and rows[1][CHECK_HEADERS.index("check status")] == "no_aio"
    assert json.loads((tmp_path / "mobile-000.json").read_text())["query"] == "a"
    assert first["device"] == "mobile"


def test_run_checks_matches_hidden_acmehub_links_to_blogs_by_title():
    from tracker.config import Blog

    goto = "https://google.com/goto?url=CAESabc"
    provider = FakeProvider({"a": SerpResult("a", STATUS_OK, shown=True, references=[
        Reference(goto, title="X Learning Path: How to Become ... - AcmeHub", source="AcmeHub", position=2)])})
    blogs = [Blog("X Learning Path: How to Become an FDE in 2026", "x", V, "fde")]
    row = dict(zip(CHECK_HEADERS, cli.run_checks([{"prompt": "a", "cluster": "fde"}], provider, datetime(2026, 11, 11),
                                                 blogs=blogs)[0]))
    # truncated, but 6 words that begin exactly one blog's title: verified
    assert (row["acme cited"], row["cited url"], row["acme probable"], row["match method"]) == (
        "yes", V, "no", "exact_title_prefix")
    assert row["our pages"] == f"#2 [exact_title_prefix] {V}"
    assert row["aio source title"] == "X Learning Path: How to Become ... - AcmeHub"
    similar = FakeProvider({"a": SerpResult("a", STATUS_OK, shown=True, references=[
        Reference(goto, title="X Learning Path: How ... - AcmeHub", source="AcmeHub", position=2)])})
    row = dict(zip(CHECK_HEADERS, cli.run_checks([{"prompt": "a", "cluster": "fde"}], similar, datetime(2026, 11, 11),
                                                 blogs=blogs)[0]))
    # too short to verify by prefix: a probable blog, not a citation
    assert (row["acme cited"], row["cited url"], row["acme probable"], row["match method"]) == (
        "no", "", "yes", "fuzzy_title")
    assert row["our pages"] == f"#2 [fuzzy_title] {V}"
    exact = FakeProvider({"a": SerpResult("a", STATUS_OK, shown=True, references=[
        Reference(goto, title="X Learning Path: How to Become an FDE in 2026 - AcmeHub", source="AcmeHub",
                  position=2)])})
    row = dict(zip(CHECK_HEADERS, cli.run_checks([{"prompt": "a", "cluster": "fde"}], exact, datetime(2026, 11, 11),
                                                 blogs=blogs)[0]))
    assert (row["acme cited"], row["cited url"], row["position"], row["match method"], row["acme probable"]) == (
        "yes", V, 2, "exact_title", "no")


def test_check_dry_run_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    (tmp_path / "active.json").write_text(json.dumps([{"prompt": "a", "cluster": "fde"}]))
    assert cli.main(["--provider", "fake", "check", "--dry-run"]) == 0
    out = next(tmp_path.glob("dry-run-*"))
    assert (out / "checks.csv").exists() and (out / "summary.csv").exists()
    from tracker.prompts import prompt_set_id
    row = next(csv.DictReader(open(out / "checks.csv")))
    assert row["prompt set"] == prompt_set_id(["a"])  # tagged with the active set's id


def test_check_without_select_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "missing.json")
    assert cli.main(["--provider", "fake", "check", "--dry-run"]) == 1


def test_select_dry_run_with_fake_drafter(tmp_path, monkeypatch):
    class Drafter:
        def draft(self, blog, cluster, n):
            if cluster.key == "fde":
                return ["forward deployed engineer salary india"], "fake:model"
            return ["best generative ai course in india", "generative ai course fees", "genai"], "fake:model"

    monkeypatch.setattr(cli, "make_drafter", lambda settings: Drafter())
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    root = cli.ROOT / "data/sample"
    code = cli.main(["--provider", "fake", "select", "--blogs", str(root / "blogs.csv"),
                     "--gsc", str(root / "gsc.csv"), "--dry-run"])
    assert code == 0
    active = json.loads((tmp_path / "active.json").read_text())
    # drafted by the LLM and also a real GSC query: the GSC version is kept
    assert {"prompt": "best generative ai course in india", "cluster": "genai", "source": "gsc",
            "prompt set": "discovery", "prompt type": "buyer"} in active
    assert all(p["prompt"] != "genai" for p in active)
    rows = list(csv.DictReader(open(next(tmp_path.glob("dry-run-*")) / "prompts.csv")))
    best = next(r for r in rows if r["prompt"] == "best generative ai course in india" and r["status"] == "active")
    assert best["source"] == "gsc" and "also from llm" in best["source inputs"]


def test_organic_rank_recorded_without_full_aio():
    org = [OrganicResult("https://www.acmehub.example/acme/blog/x/", position=3)]
    provider = FakeProvider({"a": SerpResult("a", STATUS_NO_AIO, organic=org),
                             "b": SerpResult("b", STATUS_INCOMPLETE, shown=True, organic=org)})
    rows = cli.run_checks([{"prompt": q, "cluster": "fde"} for q in ("a", "b")], provider, datetime(2026, 11, 6))
    for r in rows:
        d = dict(zip(CHECK_HEADERS, r))
        assert d["organic rank"] == 3 and d["rank match"] == "url"
        assert d["acme cited"] == ""  # still unknown / not applicable


def test_select_survives_every_llm_failing(tmp_path, monkeypatch, caplog):
    from tracker.llm import LLMChain, LLMClient, LLMError
    from tracker.prompts import LLMDrafter

    class Down(LLMClient):
        provider = "fake"

        def complete(self, prompt):
            raise LLMError("timed out after 60s")

    chain = LLMChain([Down("a"), Down("b")], backoff=0, sleep=lambda s: None)
    monkeypatch.setattr(cli, "make_drafter", lambda settings: LLMDrafter(chain))
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    root = cli.ROOT / "data/sample"
    code = cli.main(["--provider", "fake", "select", "--blogs", str(root / "blogs.csv"),
                     "--gsc", str(root / "gsc.csv"), "--dry-run"])
    assert code == 0
    assert "LLM drafting stopped" in caplog.text and "Traceback" not in caplog.text


def test_select_without_any_llm_configured(tmp_path, monkeypatch, caplog):
    # conftest.offline_env clears every key, so build_chain finds nothing configured
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    root = cli.ROOT / "data/sample"
    code = cli.main(["--provider", "fake", "select", "--blogs", str(root / "blogs.csv"),
                     "--gsc", str(root / "gsc.csv"), "--dry-run"])
    assert code == 0 and "no LLM provider configured" in caplog.text


def _select(tmp_path, monkeypatch, *extra, blogs=True):
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    root = cli.ROOT / "data/sample"
    argv = ["--provider", "fake", "select", "--gsc", str(root / "gsc.csv"), "--dry-run", *extra]
    if blogs:
        argv += ["--blogs", str(root / "blogs.csv")]
    code = cli.main(argv)
    active = json.loads((tmp_path / "active.json").read_text()) if (tmp_path / "active.json").exists() else []
    return code, active


def test_source_gsc_never_touches_the_llm(tmp_path, monkeypatch):
    def boom(settings):
        raise AssertionError("LLM must not be used with --source gsc")

    monkeypatch.setattr(cli, "make_drafter", boom)
    code, active = _select(tmp_path, monkeypatch, "--source", "gsc", blogs=False)
    assert code == 0
    assert {p["prompt"] for p in active} == {"forward deployed engineer salary india",
                                             "best generative ai course in india", "generative ai course fees"}
    assert {p["source"] for p in active} == {"gsc"}  # "forward deployed engineer" has no BOFU term


def test_both_falls_back_to_gsc_only_when_every_llm_fails(tmp_path, monkeypatch, caplog):
    from tracker.llm import LLMChain, LLMClient, LLMError
    from tracker.prompts import LLMDrafter

    class Down(LLMClient):
        provider = "openrouter"

        def complete(self, prompt):
            raise LLMError("HTTP 529", retryable=True)

    chain = LLMChain([Down("a:free"), Down("b:free")], max_retries=2, backoff=0, sleep=lambda s: None)
    monkeypatch.setattr(cli, "make_drafter", lambda settings: LLMDrafter(chain))
    code, active = _select(tmp_path, monkeypatch)
    assert code == 0
    assert active and {p["source"] for p in active} == {"gsc"}
    assert "continuing with GSC candidates only" in caplog.text


def test_source_llm_requires_blogs(tmp_path, monkeypatch, caplog):
    code, _ = _select(tmp_path, monkeypatch, "--source", "llm", blogs=False)
    assert code == 2 and "--blogs is required" in caplog.text


def test_limit_drafts_only_first_n_blogs(tmp_path, monkeypatch, caplog):
    import logging

    seen = []

    class Drafter:
        def draft(self, blog, cluster, n):
            seen.append(blog.title)
            return ["best generative ai course for working professionals"], "fake:model"

    monkeypatch.setattr(cli, "make_drafter", lambda settings: Drafter())
    with caplog.at_level(logging.INFO):
        code, _ = _select(tmp_path, monkeypatch, "--source", "llm", "--limit", "1", "--no-probe")
    assert code == 0
    assert seen == ["What Is a Forward Deployed Engineer? Role and Salary in India"]  # first of 2 sample blogs
    assert "drafting 1/1 via fake:model" in caplog.text


def test_no_limit_drafts_all_blogs(tmp_path, monkeypatch):
    seen = []

    class Drafter:
        def draft(self, blog, cluster, n):
            seen.append(blog.title)
            return [], "fake:model"

    monkeypatch.setattr(cli, "make_drafter", lambda settings: Drafter())
    _select(tmp_path, monkeypatch, "--source", "llm", "--no-probe")
    assert len(seen) == 2


def test_provider_flag_after_the_command(tmp_path, monkeypatch, capsys):
    assert cli.main(["probe", "--provider", "fake", "what is a forward deployed engineer"]) == 0
    assert "status: no_aio" in capsys.readouterr().out


def test_serp_provider_env_selects_provider_for_every_command(tmp_path, monkeypatch, caplog):
    import logging

    monkeypatch.setenv("SERP_PROVIDER", "fake")
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    (tmp_path / "active.json").write_text(json.dumps([{"prompt": "a", "cluster": "fde"}]))
    with caplog.at_level(logging.INFO):
        assert cli.main(["probe", "q"]) == 0
        assert cli.main(["check", "--dry-run"]) == 0
        code, _ = _select(tmp_path, monkeypatch, "--source", "gsc", blogs=False)
    assert code == 0
    assert caplog.text.count("SERP provider: fake") == 3


def test_flag_beats_env_and_missing_credentials_are_a_clear_error(monkeypatch, caplog):
    monkeypatch.setenv("SERP_PROVIDER", "fake")
    assert cli.main(["probe", "--provider", "dataforseo", "q"]) == 2
    assert "SERP provider 'dataforseo': DATAFORSEO_LOGIN and DATAFORSEO_PASSWORD must be set" in caplog.text
    assert "Traceback" not in caplog.text


def _check(tmp_path, monkeypatch, *extra):
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    (tmp_path / "active.json").write_text(json.dumps([{"prompt": "a", "cluster": "fde"},
                                                      {"prompt": "b", "cluster": "genai"}]))
    code = cli.main(["--provider", "fake", "check", "--dry-run", *extra])
    out = next(tmp_path.glob("dry-run-*"))
    return code, list(csv.DictReader(open(out / "checks.csv"))), list(csv.DictReader(open(out / "summary.csv")))


def test_check_uses_devices_setting_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_settings", lambda: {"max_serp_calls": 10, "devices": ["desktop"]})
    code, checks, summary = _check(tmp_path, monkeypatch)
    assert code == 0 and {r["device"] for r in checks} == {"desktop"} and len(checks) == 2
    assert [(r["cluster"], r["device"]) for r in summary] == [("fde", "desktop"), ("genai", "desktop"),
                                                             ("ALL", "desktop")]


def test_device_flag_overrides_and_runs_each_device(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_settings", lambda: {"max_serp_calls": 10, "devices": ["desktop"]})
    code, checks, summary = _check(tmp_path, monkeypatch, "--device", "mobile", "--device", "desktop")
    assert code == 0
    assert [(r["prompt"], r["device"]) for r in checks] == [("a", "mobile"), ("b", "mobile"),
                                                           ("a", "desktop"), ("b", "desktop")]
    keys = [(r["cluster"], r["device"]) for r in summary]
    assert keys == [("fde", "desktop"), ("fde", "mobile"), ("genai", "desktop"), ("genai", "mobile"),
                    ("ALL", "desktop"), ("ALL", "mobile"), ("ALL", "ALL")]
    assert summary[-1]["checks"] == "4"


def test_unknown_device_in_settings_is_a_clear_error(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(cli, "load_settings", lambda: {"max_serp_calls": 10, "devices": ["tablet"]})
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    (tmp_path / "active.json").write_text("[]")
    assert cli.main(["--provider", "fake", "check", "--dry-run"]) == 2
    assert "unknown device(s) tablet" in caplog.text


def test_probe_uses_first_device(monkeypatch, caplog):
    import logging

    monkeypatch.setattr(cli, "load_settings", lambda: {"devices": ["desktop", "mobile"]})
    with caplog.at_level(logging.INFO):
        assert cli.main(["probe", "--provider", "fake", "q"]) == 0
    assert "SERP provider: fake (desktop)" in caplog.text


def test_per_command_default_provider(monkeypatch):
    settings = cli.load_settings()
    parse = cli.build_parser().parse_args
    assert cli.provider_name(parse(["check"]), settings) == "brightdata"
    assert cli.provider_name(parse(["probe", "q"]), settings) == "brightdata"
    assert settings["serp_fallback"]["check"] == "dataforseo"
    assert cli.provider_name(parse(["select", "--gsc", "x.csv"]), settings) == "serphouse"
    assert cli.provider_name(parse(["check", "--provider", "serphouse"]), settings) == "serphouse"


def test_serp_provider_env_overrides_the_default_with_a_warning(monkeypatch, caplog):
    monkeypatch.setenv("SERP_PROVIDER", "serphouse")
    args = cli.build_parser().parse_args(["check"])
    assert cli.provider_name(args, cli.load_settings()) == "serphouse"
    assert "SERP_PROVIDER=serphouse overrides the check default (brightdata)" in caplog.text


def test_check_logs_estimated_cost(tmp_path, monkeypatch, caplog):
    import logging

    monkeypatch.setattr(cli, "load_settings", lambda: {"max_serp_calls": 10, "devices": ["desktop", "mobile"],
                                                      "cost_per_check_usd": {"fake": 0.004}})
    with caplog.at_level(logging.INFO):
        code, _, _ = _check(tmp_path, monkeypatch)
    assert code == 0
    assert "estimated cost: 4 checks x $0.004 = $0.02 on fake" in caplog.text  # 2 prompts x 2 devices


def test_drafted_candidates_saved_before_any_probe(tmp_path, monkeypatch):
    seen_on_disk = []

    class Drafter:
        def draft(self, blog, cluster, n):
            return ["best generative ai course for working professionals", "genai course fees in india"], "fake:m"

    class Provider(FakeProvider):
        def fetch_ai_overview(self, query, retry_incomplete=True):
            files = list(tmp_path.glob("dry-run-*/candidates.csv"))
            seen_on_disk.append(len(list(csv.DictReader(open(files[0])))) if files else 0)
            return super().fetch_ai_overview(query, retry_incomplete)

    monkeypatch.setattr(cli, "make_drafter", lambda settings: Drafter())
    monkeypatch.setattr(cli, "get_provider", lambda name, budget, device="mobile": Provider(budget=budget))
    code, _ = _select(tmp_path, monkeypatch, "--source", "llm")
    assert code == 0 and seen_on_disk and seen_on_disk[0] == 4  # 2 blogs x 2 drafts, on disk before probe 1
    rows = list(csv.DictReader(open(next(tmp_path.glob("dry-run-*/candidates.csv")))))
    assert rows[0] == {"prompt": "best generative ai course for working professionals", "cluster": "fde",
                       "source": "llm", "intent": "best", "source blog": rows[0]["source blog"]}


def _prompt_file(tmp_path, text):
    path = tmp_path / "prompts.csv"
    path.write_text(text)
    return str(path)


def test_source_none_uses_only_the_prompt_file(tmp_path, monkeypatch):
    def boom(settings):
        raise AssertionError("no drafting with --prompts and --source none")

    monkeypatch.setattr(cli, "make_drafter", boom)
    path = _prompt_file(tmp_path, "prompt,cluster\nbest fde course in india,fde\nfde course fees,fde\n"
                                  "best fde course in india,fde\nnot a cluster prompt here,xyz\n")
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    provider = FakeProvider({q: SerpResult(q, STATUS_INCOMPLETE, shown=True)
                             for q in ("best fde course in india", "fde course fees")})
    monkeypatch.setattr(cli, "get_provider", lambda name, budget, device="mobile": provider)
    code = cli.main(["select", "--source", "none", "--prompts", path, "--dry-run"])
    assert code == 0
    active = json.loads((tmp_path / "active.json").read_text())
    assert sorted((p["prompt"], p["cluster"], p["source"], p["prompt set"]) for p in active) == [
        ("best fde course in india", "fde", "manual", "discovery"), ("fde course fees", "fde", "manual", "discovery")]
    assert sorted(provider.calls) == ["best fde course in india", "fde course fees"]  # duplicate never probed
    rows = list(csv.DictReader(open(next(tmp_path.glob("dry-run-*")) / "prompts.csv")))
    assert any(r["reason"] == "exact duplicate" for r in rows)


def test_prompts_combine_with_gsc_and_reuse_a_saved_candidates_file(tmp_path, monkeypatch):
    path = _prompt_file(tmp_path, "prompt,cluster,source,intent,source blog\n"
                                  "best generative ai course in india,genai,llm,best,Some blog\n"
                                  "generative ai course for working professionals,genai,llm,,Some blog\n")
    code, active = _select(tmp_path, monkeypatch, "--source", "gsc", "--prompts", path, "--no-probe", blogs=False)
    assert code == 0
    by_prompt = {p["prompt"]: p["source"] for p in active}
    assert by_prompt["best generative ai course in india"] == "gsc"  # GSC version wins the duplicate
    # no GSC match and no probe, but kept: --prompts with --no-probe is a curated list
    assert by_prompt["generative ai course for working professionals"] == "llm"


def test_source_none_without_prompts_is_an_error(tmp_path, monkeypatch, caplog):
    code, _ = _select(tmp_path, monkeypatch, "--source", "none", blogs=False)
    assert code == 2 and "--source none needs --prompts" in caplog.text


def test_check_prompt_file_leaves_active_prompts_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    real = json.dumps([{"prompt": "the real set", "cluster": "fde"}])
    (tmp_path / "active.json").write_text(real)
    path = _prompt_file(tmp_path, "prompt,cluster\nwhat is a forward deployed engineer,fde\n"
                                  "best generative ai course in india,genai\n")
    assert cli.main(["--provider", "fake", "check", "--prompts", path, "--dry-run"]) == 0
    checks = list(csv.DictReader(open(next(tmp_path.glob("dry-run-*")) / "checks.csv")))
    assert [r["prompt"] for r in checks] == ["what is a forward deployed engineer", "best generative ai course in india"]
    assert (tmp_path / "active.json").read_text() == real
    assert {r["prompt set"] for r in checks} == {"file:" + Path(path).name}  # never passes as the active set


def test_check_aborts_before_any_call_when_over_max_cost(tmp_path, monkeypatch, caplog):
    calls = []
    monkeypatch.setattr(cli, "load_settings", lambda: {"max_serp_calls": 10, "devices": ["desktop"],
                                                      "cost_per_check_usd": {"fake": 0.25}})
    ok_row = ["ok" if h == "check status" else "" for h in CHECK_HEADERS]
    monkeypatch.setattr(cli, "run_checks", lambda *a, **k: calls.append(a) or k["on_row"](ok_row))
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    (tmp_path / "active.json").write_text(json.dumps([{"prompt": "a", "cluster": "fde"},
                                                      {"prompt": "b", "cluster": "fde"}]))
    assert cli.main(["--provider", "fake", "check", "--dry-run", "--max-cost", "0.40"]) == 3
    assert calls == [] and "estimated cost $0.50 is over --max-cost $0.40" in caplog.text
    assert cli.main(["--provider", "fake", "check", "--dry-run", "--max-cost", "0.50"]) == 0


def test_check_appends_to_the_cost_log(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_settings", lambda: {"max_serp_calls": 10, "devices": ["desktop"],
                                                      "cost_per_check_usd": {"fake": 0.004}})
    _check(tmp_path, monkeypatch)
    _check(tmp_path, monkeypatch)
    rows = list(csv.DictReader(open(tmp_path / "cost_log.csv")))
    assert len(rows) == 2
    assert {k: rows[0][k] for k in ("command", "provider", "devices", "checks", "serp calls", "estimated usd",
                                    "billed usd")} == {"command": "check", "provider": "fake", "devices": "desktop",
                                                       "checks": "2", "serp calls": "2", "estimated usd": "0.0080",
                                                       "billed usd": ""}


def test_dataforseo_tracks_billed_cost(load_fixture):
    from tests.test_dataforseo import FakeResponse, FakeSession
    from tracker.checks.dataforseo import DataForSeoProvider

    session = FakeSession([FakeResponse(body=load_fixture("dataforseo/aio_fde_salary_india_desktop.json")),
                           FakeResponse(body=load_fixture("dataforseo/no_tasks_ok_envelope.json"))])
    provider = DataForSeoProvider("l", "p", session=session, backoff=0)
    provider.fetch_ai_overview("a")
    provider.fetch_ai_overview("b")
    assert provider.spent_usd == pytest.approx(0.004)  # the empty-tasks response cost 0


def test_select_prompts_no_probe_keeps_the_curated_file(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    path = _prompt_file(tmp_path, "prompt,cluster\nwhat is a forward deployed engineer,fde\n"
                                  "best generative ai course in india,genai\n")
    assert cli.main(["select", "--source", "none", "--prompts", path, "--no-probe", "--dry-run"]) == 0
    assert sorted(p["prompt"] for p in json.loads((tmp_path / "active.json").read_text())) == [
        "best generative ai course in india", "what is a forward deployed engineer"]
    rows = list(csv.DictReader(open(next(tmp_path.glob("dry-run-*")) / "prompts.csv")))
    assert {r["reason"] for r in rows} == {"curated, not probed"}


def test_max_cost_caps_retries_and_the_cost_log_counts_them(tmp_path, monkeypatch, caplog):
    from tracker.checks.base import BudgetExceeded, SerpProvider

    class Retrying(SerpProvider):  # every check fails transiently once, then retries (2 billed calls)
        name, device, spent_usd = "fake", "desktop", None

        def __init__(self, budget):
            self.budget = budget

        def fetch_ai_overview(self, query, retry_incomplete=True):
            self.budget.spend()
            try:
                self.budget.spend()
            except BudgetExceeded:
                return SerpResult.failed(query, "task status: 40101 Internal SE Server Error.")
            return SerpResult(query, STATUS_NO_AIO)

    monkeypatch.setattr(cli, "load_settings", lambda: {"max_serp_calls": 10, "devices": ["desktop"],
                                                      "cost_per_check_usd": {"fake": 0.004}})
    monkeypatch.setattr(cli, "make_provider", lambda args, settings, budget, device: Retrying(budget))
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    (tmp_path / "active.json").write_text(json.dumps([{"prompt": "a", "cluster": "fde"},
                                                      {"prompt": "b", "cluster": "fde"}]))
    import logging

    caplog.set_level(logging.INFO, logger="tracker")
    assert cli.main(["check", "--dry-run", "--max-cost", "0.012"]) == 0  # $0.008 planned, room for 1 retry
    assert "allows 3 SERP calls: 2 checks + up to 1 retries" in caplog.text
    row = list(csv.DictReader(open(tmp_path / "cost_log.csv")))[0]
    assert (row["checks"], row["serp calls"], row["estimated usd"]) == ("2", "3", "0.0120")  # never over the cap


class _Failing(SerpProvider):
    """A provider whose every check fails, as Bright Data does after its own retry on a render timeout."""
    name, device, spent_usd = "brightdata", "desktop", None

    def __init__(self, budget):
        self.budget = budget

    def fetch_ai_overview(self, query, retry_incomplete=True):
        self.budget.spend()
        return SerpResult.failed(query, "Bright Data status 502: expect_element")


def test_retry_pass_rechecks_failed_prompts_before_they_are_written(caplog):
    caplog.set_level("INFO")
    ok = SerpResult("x", STATUS_OK, shown=True, references=[Reference(V, position=3)])

    class Flaky(_Failing):
        """a fails twice then answers; b always fails; c answers at once."""
        def __init__(self, budget):
            super().__init__(budget)
            self.tries = {}

        def fetch_ai_overview(self, query, retry_incomplete=True):
            self.tries[query] = self.tries.get(query, 0) + 1
            if query == "c" or (query == "a" and self.tries[query] > 2):
                self.budget.spend()
                return ok
            return super().fetch_ai_overview(query)
    budget = CallBudget(20)
    provider, saved = Flaky(budget), []
    rows = cli.run_checks([{"prompt": q, "cluster": "fde"} for q in "abc"], provider, datetime(2026, 11, 19),
                          on_row=saved.append, recheck_attempts=2)
    col, st, pv = (CHECK_HEADERS.index(h) for h in ("prompt", "check status", "provider"))
    assert [(r[col], r[st], r[pv]) for r in saved] == [("c", "ok", "brightdata"), ("a", "ok", "brightdata"),
                                                       ("b", "failed", "brightdata")]
    assert saved == rows and provider.tries == {"a": 3, "b": 3, "c": 1}  # 1 first pass + up to 2 rechecks
    assert "re-checking 2 failed prompts on brightdata, up to 2 attempts each" in caplog.text
    assert "retry pass: 1 of 2 recovered on brightdata; 1 still failed" in caplog.text
    # turned off: one try each, no retry pass
    provider = Flaky(CallBudget(20))
    cli.run_checks([{"prompt": q, "cluster": "fde"} for q in "abc"], provider, datetime(2026, 11, 19), recheck_attempts=0)
    assert provider.tries == {"a": 1, "b": 1, "c": 1}


def test_a_run_cut_short_in_the_retry_pass_still_saves_the_failed_checks():
    class Interrupted(_Failing):
        def recheck(self, query, attempts=2):
            raise KeyboardInterrupt
    saved = []
    with pytest.raises(KeyboardInterrupt):
        cli.run_checks([{"prompt": "a", "cluster": "fde"}], Interrupted(CallBudget(5)), datetime(2026, 11, 19),
                       on_row=saved.append)
    assert [r[CHECK_HEADERS.index("check status")] for r in saved] == ["failed"]


def _fallback_run(tmp_path, monkeypatch, max_cost=None, fail=("a", "b")):
    monkeypatch.setattr(cli, "load_settings", lambda: {
        "max_serp_calls": 10, "devices": ["desktop"], "serp_provider": {"check": "brightdata"},
        "serp_fallback": {"check": "dataforseo"}, "cost_per_check_usd": {"dataforseo": 0.004}})
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    (tmp_path / "active.json").write_text(json.dumps([{"prompt": q, "cluster": "fde"} for q in ("a", "b", "c")]))
    ok = SerpResult("x", STATUS_OK, shown=True, references=[Reference(V, position=3)])

    class Primary(_Failing):
        def fetch_ai_overview(self, query, retry_incomplete=True):
            return super().fetch_ai_overview(query) if query in fail else (self.budget.spend() or ok)

    def provider(name, budget=None, device="desktop"):
        if name == "brightdata":
            return Primary(budget)
        fake = FakeProvider({q: ok for q in "abc"}, budget=budget, device=device)
        fake.name = "dataforseo"
        return fake
    monkeypatch.setattr(cli, "get_provider", provider)
    argv = ["check", "--dry-run"] + (["--max-cost", str(max_cost)] if max_cost is not None else [])
    code = cli.main(argv)
    out = next(tmp_path.glob("dry-run-*"))
    return code, list(csv.DictReader(open(out / "checks.csv")))


def test_failed_checks_fall_back_to_dataforseo_and_say_so(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    code, rows = _fallback_run(tmp_path, monkeypatch)
    assert code == 0
    # a and b fail, then fail the retry pass too: they are written last, after the fallback
    assert [(r["prompt"], r["provider"], r["check status"]) for r in rows] == [
        ("c", "brightdata", "ok"), ("a", "dataforseo", "ok"), ("b", "dataforseo", "ok")]
    assert "retry pass: 0 of 2 recovered on brightdata; 2 still failed" in caplog.text
    assert list(CHECK_HEADERS).index("provider") == 23  # column X, after W
    assert "2 fell back to dataforseo (2 calls)" in caplog.text
    costs = list(csv.DictReader(open(tmp_path / "cost_log.csv")))
    assert [(c["provider"], c["checks"], c["serp calls"], c["estimated usd"]) for c in costs] == [
        ("brightdata", "1", "7", ""), ("dataforseo", "2", "2", "0.0080")]  # 3 first-pass calls + 2 x 2 rechecks


def test_max_cost_caps_only_the_dataforseo_fallback(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    # $0.004 allows one DataForSEO call: the second failed check stays failed; Bright Data isn't capped
    code, rows = _fallback_run(tmp_path, monkeypatch, max_cost=0.004)
    assert code == 0
    assert [(r["provider"], r["check status"]) for r in rows] == [
        ("brightdata", "ok"), ("dataforseo", "ok"), ("brightdata", "failed")]
    assert "caps the dataforseo fallback at 1 calls" in caplog.text


def test_no_fallback_without_dataforseo_credentials(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(cli, "load_settings", lambda: {
        "max_serp_calls": 10, "devices": ["desktop"], "serp_fallback": {"check": "dataforseo"}})
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    (tmp_path / "active.json").write_text(json.dumps([{"prompt": "a", "cluster": "fde"}]))
    assert cli.main(["--provider", "fake", "check", "--dry-run"]) == 0
    assert "no dataforseo fallback: DATAFORSEO_LOGIN" in caplog.text


def _cost_log(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(COST_HEADERS)
        w.writerows(rows)


def test_month_credits_counts_this_months_bright_data_calls(tmp_path):
    _cost_log(cli.COST_LOG, [["2026-11-02", "06:30", "check", "brightdata", "desktop", "38", "41", "", ""],
                             ["2026-11-02", "06:30", "check", "dataforseo", "desktop", "3", "3", "0.0120", ""],
                             ["2026-10-30", "06:30", "check", "brightdata", "desktop", "38", "40", "", ""]])

    class Store:  # the Sheet: one row the local log also has, one from GitHub Actions
        def read_costs(self):
            return [dict(zip(COST_HEADERS, r)) for r in (
                ["2026-11-02", "06:30", "check", "brightdata", "desktop", "38", "41", "", ""],
                ["2026-11-05", "06:31", "check", "brightdata", "desktop", "38", "39", "", ""])]
    assert cli.month_credits("brightdata", Store(), datetime(2026, 11, 16)) == 41 + 39
    assert cli.month_credits("brightdata", None, datetime(2026, 11, 16)) == 41


def test_credit_guard_stops_before_any_call_and_never_falls_back(tmp_path, monkeypatch, caplog):
    # 4,480 used this month + 3 prompts x 1.5 (about 5) passes a limit of 4,484
    _cost_log(cli.COST_LOG, [[datetime.now().strftime("%Y-%m-%d"), "06:30", "check", "brightdata", "desktop",
                              "38", "4480", "", ""]])
    calls = []
    monkeypatch.setattr(cli, "run_checks", lambda *a, **k: calls.append(a) or [])
    monkeypatch.setattr(cli, "load_settings", lambda: {
        "max_serp_calls": 10, "devices": ["desktop"], "serp_provider": {"check": "brightdata"},
        "serp_fallback": {"check": "dataforseo"}, "brightdata_credits": {"per_prompt": 1.5, "monthly_limit": 4484}})
    monkeypatch.setattr(cli, "get_provider", lambda name, budget=None, device="desktop": _Failing(budget))
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    (tmp_path / "active.json").write_text(json.dumps([{"prompt": q, "cluster": "fde"} for q in "abc"]))
    assert cli.main(["check", "--dry-run"]) == 6
    assert calls == []
    assert "4480 used this month + about 5 for this run would pass the monthly limit of 4484" in caplog.text
    assert "nothing falls back to DataForSEO" in caplog.text


def test_credit_guard_caps_the_run_at_the_credits_left(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    _cost_log(cli.COST_LOG, [[datetime.now().strftime("%Y-%m-%d"), "06:30", "check", "brightdata", "desktop",
                              "38", "4490", "", ""]])
    seen = {}

    def run_checks(prompts, provider, *a, **k):
        seen["max_calls"] = provider.budget.max_calls
        return []
    monkeypatch.setattr(cli, "run_checks", run_checks)
    monkeypatch.setattr(cli, "load_settings", lambda: {
        "max_serp_calls": 300, "devices": ["desktop"], "serp_provider": {"check": "brightdata"},
        "brightdata_credits": {"per_prompt": 1.5, "monthly_limit": 4500}})
    monkeypatch.setattr(cli, "get_provider", lambda name, budget=None, device="desktop": _Failing(budget))
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    (tmp_path / "active.json").write_text(json.dumps([{"prompt": q, "cluster": "fde"} for q in "abcd"]))
    cli.main(["check", "--dry-run"])
    assert seen["max_calls"] == 10  # 4 x 1.5 = 6 fits; retries stop at the 10 credits left
    assert "4490 used this month; this run needs about 6 (4 checks x 1.5); limit 4500" in caplog.text


def test_fallback_is_capped_at_max_fallback_calls(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    monkeypatch.setattr(cli, "load_settings", lambda: {
        "max_serp_calls": 10, "devices": ["desktop"], "serp_provider": {"check": "brightdata"},
        "serp_fallback": {"check": "dataforseo"}, "max_fallback_calls": 1})
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    (tmp_path / "active.json").write_text(json.dumps([{"prompt": q, "cluster": "fde"} for q in "ab"]))
    ok = SerpResult("x", STATUS_OK, shown=True, references=[Reference(V, position=3)])

    def provider(name, budget=None, device="desktop"):
        if name == "brightdata":
            return _Failing(budget)
        fake = FakeProvider({q: ok for q in "ab"}, budget=budget, device=device)
        fake.name = "dataforseo"
        return fake
    monkeypatch.setattr(cli, "get_provider", provider)
    cli.main(["check", "--dry-run"])
    rows = list(csv.DictReader(open(next(tmp_path.glob("dry-run-*")) / "checks.csv")))
    assert [(r["provider"], r["check status"]) for r in rows] == [("dataforseo", "ok"), ("brightdata", "failed")]
    assert "dataforseo fallback: at most 1 calls this run" in caplog.text


def test_checks_are_saved_in_batches_as_they_complete(tmp_path, monkeypatch):
    saved = []

    class Writer:
        def append_checks(self, rows):
            saved.append(len(rows))
    saver = cli.CheckSaver(Writer(), every=10)
    for i in range(23):
        saver.add([i])
    assert saved == [10, 10]
    saver.flush()
    assert saved == [10, 10, 3] and len(saver.rows) == 23


def test_an_interrupted_check_keeps_the_rows_and_costs_it_paid_for(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_settings", lambda: {"max_serp_calls": 50, "devices": ["desktop"],
                                                      "save_checks_every": 10})
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    (tmp_path / "active.json").write_text(json.dumps([{"prompt": f"p{i}", "cluster": "fde"} for i in range(30)]))
    ok = SerpResult("x", STATUS_OK, shown=True, references=[Reference(V, position=3)])

    class Slow(FakeProvider):  # the job is killed during the 15th check
        def fetch_ai_overview(self, query, retry_incomplete=True):
            if self.budget.used == 14:
                raise KeyboardInterrupt
            self.budget.spend()
            return ok
    monkeypatch.setattr(cli, "get_provider", lambda name, budget=None, device="desktop": Slow(budget=budget))
    with pytest.raises(KeyboardInterrupt):
        cli.main(["--provider", "fake", "check", "--dry-run"])
    rows = list(csv.DictReader(open(next(tmp_path.glob("dry-run-*")) / "checks.csv")))
    assert [r["prompt"] for r in rows] == [f"p{i}" for i in range(14)]  # the 10-row batch and the 4 after it
    costs = list(csv.DictReader(open(tmp_path / "cost_log.csv")))
    assert [(c["checks"], c["serp calls"]) for c in costs] == [("14", "14")]


def test_select_clusters_drafts_without_touching_the_active_set(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    (tmp_path / "active.json").write_text("[]")
    prompts = tmp_path / "p.csv"
    prompts.write_text("prompt,cluster\nbest quantum computing course in india,quantum\n"
                       "is a quantum computing course worth it,quantum\n")
    assert cli.main(["select", "--source", "none", "--prompts", str(prompts), "--no-probe",
                     "--clusters", "quantum", "--keep-top", "1"]) == 0
    assert (tmp_path / "active.json").read_text() == "[]"
    assert not list(tmp_path.glob("*run-*"))
    rows = list(csv.DictReader(open(next(tmp_path.glob("draft-*")) / "prompts.csv")))
    assert {r["status"] for r in rows} == {"draft"} and {r["cluster"] for r in rows} == {"quantum"}
    assert cli.main(["select", "--source", "none", "--prompts", str(prompts), "--clusters", "robotics"]) == 2


@pytest.mark.frozen
def test_select_leaves_the_frozen_core_set_alone(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    from tracker.config import load_clusters
    monkeypatch.setattr(cli, "load_clusters", lambda active_only=True, path=None: [
        c for c in load_clusters(active_only=False) if c.key in ("fde", "genai")])
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    core = [{"prompt": "best fde course in india", "cluster": "fde", "source": "gsc"},
            {"prompt": "genai course fees", "cluster": "genai", "source": "llm"}]
    (tmp_path / "active.json").write_text(json.dumps(core))
    gsc = tmp_path / "gsc.csv"
    gsc.write_text("query,impressions\nforward deployed engineer course fees,500\n")
    assert cli.main(["select", "--source", "gsc", "--gsc", str(gsc), "--no-probe", "--dry-run"]) == 0
    assert json.loads((tmp_path / "active.json").read_text()) == core
    assert not list(tmp_path.glob("dry-run-*"))  # nothing selected, nothing written
    assert "every active cluster is frozen" in caplog.text
    assert cli.main(["select", "--clusters", "fde", "--source", "gsc", "--gsc", str(gsc)]) == 2


@pytest.mark.frozen
def test_discovery_adds_to_the_frozen_core_and_skips_prompts_it_already_has(tmp_path, monkeypatch):
    from tracker.config import load_clusters
    monkeypatch.setattr(cli, "load_clusters", lambda active_only=True, path=None: [
        c for c in load_clusters(active_only=False) if c.key in ("fde", "genai", "quantum")])
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    core = [{"prompt": "best fde course in india", "cluster": "fde", "source": "gsc"},
            {"prompt": "quantum computing salary in india", "cluster": "quantum", "source": "gsc"},
            {"prompt": "quantum computing jobs", "cluster": "quantum", "prompt set": "discovery"}]  # last month's
    (tmp_path / "active.json").write_text(json.dumps(core))
    prompts = tmp_path / "p.csv"
    prompts.write_text("prompt,cluster\nquantum computing course in india,quantum\nfde course fees,fde\n"
                       "quantum computing salary in india,quantum\n")
    assert cli.main(["select", "--source", "none", "--prompts", str(prompts), "--no-probe", "--dry-run"]) == 0
    active = json.loads((tmp_path / "active.json").read_text())
    assert [(p["prompt"], p.get("prompt set", "")) for p in active] == [
        ("best fde course in india", ""), ("quantum computing salary in india", ""),
        ("quantum computing course in india", "discovery")]  # last month's pool rotated out
    rows = {r["prompt"]: r for r in csv.DictReader(open(next(tmp_path.glob("dry-run-*")) / "prompts.csv"))}
    assert "fde course fees" not in rows  # frozen cluster: never drafted
    assert rows["quantum computing salary in india"]["reason"] == "already in the Prompts tab (core)"



def test_select_writes_only_discovery_rows_to_the_sheet_and_rotates_the_old_pool(tmp_path, monkeypatch):
    from tracker.output import PROMPT_HEADERS, SheetsWriter
    from tests.test_sheets import FakeBook
    store = SheetsWriter(book=FakeBook())
    monkeypatch.setattr(SheetsWriter, "from_env", classmethod(lambda cls: store))
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "ACTIVE_PROMPTS", tmp_path / "active.json")
    row = lambda p, c, s, status="active": [{"prompt": p, "cluster": c, "status": status, "prompt set": s}.get(h, "")
                                            for h in PROMPT_HEADERS]
    store.write_prompts([row("best fde course in india", "fde", ""), row("ai operations course fees", "aiops", "core"),
                         row("ai operations jobs", "aiops", "discovery")])
    prompts = tmp_path / "p.csv"
    prompts.write_text("prompt,cluster\nbest ai operations course in india,aiops\n")
    assert cli.main(["select", "--source", "none", "--prompts", str(prompts), "--no-probe"]) == 0
    rows = {r["prompt"]: r for r in store.read_prompts()}
    assert rows["best fde course in india"]["status"] == "active" and rows["ai operations course fees"]["status"] == "active"
    assert rows["ai operations jobs"]["status"] == "rotated"
    new = rows["best ai operations course in india"]
    assert (new["status"], new["prompt set"], new["prompt type"]) == ("active", "discovery", "buyer")
    assert {p["prompt set"] for p in json.loads((tmp_path / "active.json").read_text())} == {"core", "discovery"}
