import pytest

from tracker.checks.base import (CallBudget, Reference, SerpResult, STATUS_FAILED, STATUS_INCOMPLETE,
                                 STATUS_NO_AIO, STATUS_OK)
from tracker.checks.fake import FakeProvider
from tracker.config import Blog, Cluster, GscQuery
from tracker.prompts import ACTIVE, Candidate, classify_intent, draft_candidates, select_prompts
from tracker.config import load_settings
from tracker.prompts.generate import DEFAULT_GEMINI_MODEL, clean_prompt, parse_searches, resolve_gemini_model

CLUSTERS = [Cluster("fde", "Forward Deployed Engineer", 1.0, True, ["fde"]),
            Cluster("genai", "Generative AI", 0.5, True, ["genai"])]
SETTINGS = {"gsc_match_threshold": 85, "dedupe_threshold": 90, "keep_top": 50, "probe_unmatched": True}


def cand(prompt, cluster="genai"):
    intent, w = classify_intent(prompt)
    return Candidate(prompt, cluster, "blog", intent, w)


def aio(q):
    return SerpResult(q, STATUS_OK, shown=True, references=[Reference("https://a.com", position=1)])


class FakeDrafter:
    def __init__(self, replies):
        self.replies = replies

    def draft(self, blog, cluster, n):
        return self.replies[blog.title][:n], "fake:model"


@pytest.mark.parametrize("prompt,intent", [
    ("genai course fees in india", "fees"),
    ("best genai course in india", "best"),
    ("genai vs data science", "comparison"),
    ("is genai course worth it", "worth"),
    ("genai for working professionals", "audience"),
    ("what is genai", "other"),
    ("fde salary in india", "salary"),
    ("fde training online", "course"),
    ("genai courses", "course"),
    ("which is better langchain or langgraph", "comparison"),
    ("fde hub reviews", "worth"),
    ("genai institute near me", "course"),
])
def test_classify_intent(prompt, intent):
    assert classify_intent(prompt)[0] == intent


def test_parse_and_clean():
    assert parse_searches('```json\n{"searches": ["A", 3, "b"]}\n```') == ["A", "b"]
    assert parse_searches("not json") == []
    assert clean_prompt('  "Is GenAI   Worth It?" ') == "is genai worth it"


def test_draft_skips_blogs_outside_active_clusters():
    blogs = [Blog("GenAI guide", "genai", cluster="genai"), Blog("Python", "python", cluster=None)]
    drafter = FakeDrafter({"GenAI guide": ["Best GenAI course?", "", "genai fees"]})
    out = draft_candidates(blogs, CLUSTERS, drafter, per_blog=4)
    assert [c.prompt for c in out] == ["best genai course", "genai fees"]


def test_gsc_match_kept_without_probe():
    provider = FakeProvider()
    gsc = [GscQuery("best genai course in india", 2000, "genai")]
    ds = select_prompts([cand("best genai course in india")], gsc, CLUSTERS, provider, SETTINGS)
    assert ds[0].status == ACTIVE and ds[0].gsc_impressions == 2000
    assert provider.calls == []


def test_unmatched_kept_only_if_probe_shows_aio():
    provider = FakeProvider({"genai course fees in india": aio("genai course fees in india"),
                             "is genai worth it for freshers": SerpResult("x", STATUS_NO_AIO),
                             "genai vs ml engineer course": SerpResult.failed("x", "timeout")})
    cands = [cand("genai course fees in india"), cand("is genai worth it for freshers"),
             cand("genai vs ml engineer course")]
    ds = {d.prompt: d for d in select_prompts(cands, [], CLUSTERS, provider, SETTINGS)}
    assert ds["genai course fees in india"].status == ACTIVE
    assert "no AI Overview" in ds["is genai worth it for freshers"].reason
    assert "probe failed" in ds["genai vs ml engineer course"].reason
    assert len(provider.calls) == 3


def test_incomplete_probe_counts_as_aio_shown():
    q = "genai course fees in india"
    provider = FakeProvider({q: SerpResult(q, STATUS_INCOMPLETE, shown=True)})
    d = select_prompts([cand(q)], [], CLUSTERS, provider, SETTINGS)[0]
    assert d.status == ACTIVE and d.probe_aio
    assert any("sources not loaded" in s for s in d.sources)
    assert provider.retry_flags == [False]  # probes never pay for the late-load retry


def test_near_duplicates_dropped_before_probing():
    provider = FakeProvider()
    cands = [cand("best genai course in india"), cand("best genai courses in india"),
             cand("top generative ai course in india"), cand("best genai course india"),
             cand("best genai course in india")]
    ds = select_prompts(cands, [], CLUSTERS, provider, SETTINGS)
    reasons = sorted(d.reason.split(" ")[0] for d in ds)
    assert "exact" in reasons and "near-duplicate" in reasons and "intent" in reasons
    assert len(provider.calls) == 2  # two per intent group are probed; the rest never cost a SERP call


def test_length_filter():
    ds = select_prompts([cand("genai"), cand(" ".join(["genai"] * 13))], [], CLUSTERS, None, SETTINGS)
    assert all("length" in d.reason for d in ds)


def test_budget_exhaustion_logged_not_crashing():
    provider = FakeProvider(budget=CallBudget(1))
    cands = [cand("genai course fees india"), cand("is genai worth it today")]
    ds = select_prompts(cands, [], CLUSTERS, provider, SETTINGS)
    assert any("budget" in d.reason for d in ds)


def test_scoring_and_keep_top():
    gsc = [GscQuery("best fde course in india", 5000, "fde"), GscQuery("what is genai", 50, "genai")]
    cands = [cand("what is genai", "genai"), cand("best fde course in india", "fde")]
    ds = select_prompts(cands, gsc, CLUSTERS, None, dict(SETTINGS, keep_top=1))
    assert ds[0].prompt == "best fde course in india" and ds[0].status == ACTIVE
    assert ds[1].status == "dropped" and "below top 1" in ds[1].reason
    assert ds[0].score > ds[1].score


def test_every_candidate_gets_a_reason():
    cands = [cand("genai"), cand("best genai course in india"), cand("genai course fees")]
    ds = select_prompts(cands, [], CLUSTERS, FakeProvider(), SETTINGS)
    assert len(ds) == 3 and all(d.reason for d in ds)


def test_gemini_model_default_settings_and_env_override(monkeypatch):
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    assert DEFAULT_GEMINI_MODEL == "gemini-3.8-flash"
    assert resolve_gemini_model({}) == "gemini-3.8-flash"
    assert resolve_gemini_model(load_settings()) == "gemini-3.8-flash"
    assert resolve_gemini_model({"gemini_model": "from-settings"}) == "from-settings"
    monkeypatch.setenv("GEMINI_MODEL", "from-env")
    assert resolve_gemini_model({"gemini_model": "from-settings"}) == "from-env"
    monkeypatch.setenv("GEMINI_MODEL", "  ")
    assert resolve_gemini_model({"gemini_model": "from-settings"}) == "from-settings"


def test_parse_searches_tolerates_prose_around_json():
    assert parse_searches('Sure! Here you go:\n{"searches": ["a b c"]}\nHope that helps.') == ["a b c"]


def test_draft_progress_log_and_all_llm_fail(caplog):
    import logging
    from tracker.llm import AllLLMsFailed

    class Flaky:
        def __init__(self):
            self.calls = 0

        def draft(self, blog, cluster, n):
            self.calls += 1
            if self.calls == 1:
                return ["best genai course in india"], "openrouter:m:free"
            raise AllLLMsFailed("all LLM options failed: openrouter:m:free")

    blogs = [Blog(f"GenAI {i}", "genai", cluster="genai") for i in range(3)]
    with caplog.at_level(logging.INFO):
        out = draft_candidates(blogs, CLUSTERS, Flaky(), per_blog=4)
    assert [c.prompt for c in out] == ["best genai course in india"] and out[0].source == "llm"
    assert "drafting 1/3 via openrouter:m:free: GenAI 0 -> 1 candidates" in caplog.text
    assert "LLM drafting stopped at blog 2/3" in caplog.text


def test_curated_prompts_kept_without_gsc_or_probe_but_still_grouped():
    from dataclasses import replace

    cands = [replace(cand(x), curated=True, source="manual") for x in (
        "fde hub fees", "fde hub cost", "fde hub price",   # third in the group: dropped
        "what is a forward deployed engineer")]                        # no GSC match: kept anyway
    ds = {d.prompt: d for d in select_prompts(cands, [], CLUSTERS, None, SETTINGS)}
    assert [p for p, d in ds.items() if d.status == ACTIVE] == ["fde hub fees", "fde hub cost",
                                                                 "what is a forward deployed engineer"]
    assert {d.reason for d in ds.values() if d.status == ACTIVE} == {"curated, not probed"}
    assert ds["fde hub price"].reason.startswith("intent group full")


def test_probe_progress_is_logged(caplog):
    import logging

    caplog.set_level(logging.INFO)
    select_prompts([cand("best genai course in india"), cand("fde course fees online")], [], CLUSTERS,
                   FakeProvider(), SETTINGS)
    assert "probe 1/2: " in caplog.text and "probe 2/2: " in caplog.text


def test_programme_cluster_drafts_for_the_programme_with_the_blog_as_context():
    from tracker.config import Blog, load_clusters
    from tracker.prompts import LLMDrafter
    quantum = next(c for c in load_clusters(active_only=False) if c.key == "quantum")
    sent = []

    class Chain:
        def complete(self, prompt):
            sent.append(prompt)
            return '{"searches": ["quantum computing course fees"]}', "fake"
    searches, _ = LLMDrafter(Chain()).draft(Blog("Grover's Algorithm Explained", "grover algorithm"), quantum, 4)
    assert searches == ["quantum computing course fees"]
    assert "Programme: Applied Quantum Computing & AI, with Metro Tech" in sent[0]
    assert "For context only, a related article (not the subject of the searches): Grover's Algorithm" in sent[0]
    assert "each includes one of: quantum computing, quantum" in sent[0]
    assert "grover algorithm" not in sent[0]  # the blog's keyword isn't offered as a subject


def test_programme_clusters_need_an_anchor_and_a_buyer_intent_term():
    from tracker.config import load_clusters
    from tracker.prompts.select import programme_filter
    aiops = next(c for c in load_clusters(active_only=False) if c.key == "aiops")
    assert programme_filter("ai operations course fees", aiops) == ""
    assert programme_filter("supply chain management salary in india", aiops) == ""
    assert programme_filter("takt time course fees", aiops).startswith("no anchor term (ai operations")
    assert programme_filter("supply chain risk mitigation strategies", aiops) == "no buyer-intent term"
    assert programme_filter("logistics vs supply chain", aiops) == ""
    assert programme_filter("takt time course fees", CLUSTERS[0]) == ""  # no anchor terms: no filter
    decisions = select_prompts([cand("takt time course fees", "aiops"), cand("ai operations course fees", "aiops")],
                               [], [aiops], None, {**SETTINGS, "probe_unmatched": False})
    assert {d.prompt: d.reason for d in decisions}["takt time course fees"].startswith("no anchor term")


def test_programme_cluster_keeps_its_intent_mix():
    from tracker.config import load_clusters
    quantum = next(c for c in load_clusters(active_only=False) if c.key == "quantum")
    prompts = ([f"quantum computing course fees option {i}" for i in range(6)]
               + [f"metro tech quantum computing course {w}" for w in ("online", "review", "india", "certificate")]
               + ["quantum computing salary in india", "quantum computing career options",
                  "quantum computing salary for freshers in india", "quantum computing careers after btech"])
    cands = []
    for p in prompts:
        c = cand(p, "quantum")
        c.source, c.impressions = "gsc", 10
        cands.append(c)
    gsc = [GscQuery(p, 10, "quantum") for p in prompts]
    settings = {**SETTINGS, "dedupe_threshold": 101, "max_per_intent_group": 99, "probe_unmatched": False,
                "programme_selection": {"keep_per_cluster": 9, "intent_caps": {"fees": 4, "salary": 2},
                                        "partner_cap": 3, "probe_all": False}}
    decisions = select_prompts(cands, gsc, [quantum], None, settings)
    kept = [d for d in decisions if d.status == ACTIVE]
    assert sum(d.candidate.intent == "fees" for d in kept) == 4
    assert sum("metro tech" in d.prompt for d in kept) == 3
    assert {d.candidate.brand_tag for d in decisions if "metro tech" in d.prompt} == {"partner"}
    assert len(kept) == 9
    reasons = {d.reason.split(" but ", 1)[1] for d in decisions if d.status != ACTIVE}
    assert {"fees quota (4) for Quantum Computing full",
            "partner-branded quota (3) for Quantum Computing full"} <= reasons


def test_programme_clusters_probe_gsc_matches_too_within_a_per_cluster_cap():
    from tracker.config import load_clusters
    quantum = next(c for c in load_clusters(active_only=False) if c.key == "quantum")
    prompts = ["quantum computing course in india", "quantum computing courses online",
               "quantum computing certification india", "best quantum computing course",
               "quantum computing course fees"]
    cands = [cand(p, "quantum") for p in prompts]
    gsc = [GscQuery(prompts[0], 500, "quantum")]  # a GSC match is probed as well
    shown = {p: aio(p) for p in prompts if p != prompts[1]}
    provider = FakeProvider(shown, budget=CallBudget(99))
    settings = {**SETTINGS, "programme_selection": {"keep_per_cluster": 20, "probes_per_cluster": 4}}
    decisions = {d.prompt: d for d in select_prompts(cands, gsc, [quantum], provider, settings)}
    assert provider.budget.used == 4
    assert decisions[prompts[0]].probed and decisions[prompts[0]].status == ACTIVE
    assert decisions[prompts[0]].reason == "kept: GSC match, AI Overview on probe"
    assert decisions[prompts[1]].reason.endswith("probe showed no AI Overview")
    assert sum(d.status == ACTIVE for d in decisions.values()) == 3
    assert any("4-probe cap for Quantum Computing used up" in d.reason for d in decisions.values())



def test_topics_skip_search_operators_quotes_and_long_queries():
    from tracker.prompts.topics import not_a_topic
    for q in ("google quantum ai ibm quantum after:2026-10-15", "qubits before:2026-01-01", "site:acmehub.example qubit",
              "qubit -site:reddit.com", "inurl:acme qubit", "intitle:qubit", '"surface code"', "\u201csurface code\u201d"):
        assert not_a_topic(q) == "search operator or quotes", q
    assert not_a_topic("why do large enterprises invest in governing a martech stack across regions") == ""  # 12 words
    assert not_a_topic("why do large enterprises invest in governing a martech stack across many regions") == (
        "longer than 12 words")
    assert not_a_topic("ewin tang") == "" and not_a_topic("surface code") == ""
