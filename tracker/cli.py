"""Command line entry point.

  python -m tracker select --blogs data/blogs.csv --gsc data/gsc.csv [--dry-run]
  python -m tracker check [--dry-run] [--save-raw]      # run twice a day at different times
  python -m tracker probe "best generative ai course in india"   # one SERP call, for spot checks
  python -m tracker report [--dry-run]                           # dashboard/index.html from the Sheet (or runs/)
  python -m tracker migrate [--dry-run]                          # one-time: import runs/ into the Sheet
  python -m tracker seo-titles                                   # read-only: blogs' <title> into blogs.csv
  python -m tracker rematch [--dry-run]                          # re-match Sheet checks from saved raw responses
  python -m tracker refresh-topic-pool [--dry-run]               # monthly: topic prompts for new blogs
  python -m tracker rebuild-looker                               # LookerData tab (plain values) from the Sheet
  python -m tracker classify-funnel [--dry-run]                  # funnel stage of every Prompts row
  python -m tracker classify-brand [--dry-run]                   # brand of every Prompts row

Every command takes --provider serphouse|dataforseo|brightdata|fake (default: SERP_PROVIDER, else
`serp_provider` in config/settings.yaml: dataforseo for check and probe, serphouse for select)
and --device desktop|mobile (repeatable; default: `devices` in config/settings.yaml).
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import signal
import sys
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Sequence

from tracker.brand import BRANDS
from tracker.checks import DEVICES, BudgetExceeded, CallBudget, get_provider
from tracker.checks.base import STATUS_FAILED, SerpResult, query_label
from tracker.config import ROOT, blogs_from_rows, load_blogs, load_brand_rules, load_clusters, load_gsc, load_settings
from tracker.config.wordpress import blog_rows
from tracker.match import match_citations, normalise_url
from tracker.output import (CHECK_HEADERS, COST_HEADERS, FUNNEL_STAGES, OVERRIDE_RULE, PROMPT_HEADERS, CsvWriter, SheetsWriter, check_row, prompt_row,
                            brand_for, funnel_for, looker_rows, looker_totals, prompt_type_for, prompts_rows, sheets_configured,
                            summarise)
from tracker.llm import build_chain
from tracker.pool import run_ordered
from tracker.prompts import (ACTIVE, CORE, DISCOVERY, DROPPED, LISTICLES, PROMPT_SETS, near_duplicates, prompt_key, prompt_set_of, CandidateLog, LLMDrafter, append_new, draft_candidates,
                             due_for_probe, gsc_candidates, load_prompt_file, probe_records, prompt_file_set_id,
                             prompt_set_id, read_prompt_file, select_prompts, tag_brands)
from tracker.prompts.curate import REPROBE_DAYS, ROTATED

log = logging.getLogger("tracker")
RUNS = ROOT / "runs"
ACTIVE_PROMPTS = RUNS / "active_prompts.json"
COST_LOG = RUNS / "cost_log.csv"
PROVIDERS = ("serphouse", "dataforseo", "brightdata", "fake")
DRAFT = "draft"  # select --clusters: kept, but not in the active set


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Minimal .env loader; real env vars win."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def run_dir(dry_run: bool, stamp: str) -> Path:
    """Per-run folder under runs/: the dry-run CSVs and select's candidates.csv go here."""
    return RUNS / f"{'dry-run' if dry_run else 'run'}-{stamp}"


def make_writer(dry_run: bool, stamp: str):
    if dry_run:
        out = run_dir(dry_run, stamp)
        log.info("dry run: writing CSVs to %s instead of Sheets", out)
        return CsvWriter(out)
    return SheetsWriter.from_env()


class ProviderError(Exception):
    """The chosen SERP provider can't be built (unknown name, device or missing credentials)."""


def resolve_devices(args, settings) -> List[str]:
    """--device (repeatable) wins over `devices` in settings.yaml; duplicates are dropped."""
    devices = args.device or settings.get("devices") or ["mobile"]
    if isinstance(devices, str):
        devices = [devices]
    devices = list(dict.fromkeys(str(d).lower() for d in devices))
    bad = [d for d in devices if d not in DEVICES]
    if bad:
        raise ProviderError(f"unknown device(s) {', '.join(bad)} in settings.yaml devices; "
                            f"use {', '.join(DEVICES)}")
    return devices


def provider_name(args, settings) -> str:
    """--provider, then SERP_PROVIDER, then the per-command default in settings.yaml."""
    default = (settings.get("serp_provider") or {}).get(args.cmd) or "serphouse"
    if args.provider:
        return args.provider.lower()
    env = os.environ.get("SERP_PROVIDER", "").strip().lower()
    if env and env != default:
        log.warning("SERP_PROVIDER=%s overrides the %s default (%s); remove it from .env to use the "
                    "per-command defaults in settings.yaml", env, args.cmd, default)
    return env or default


def make_provider(args, settings, budget: CallBudget, device: str = "mobile"):
    name = provider_name(args, settings)
    try:
        provider = get_provider(name, budget, device=device)
    except ValueError as exc:
        raise ProviderError(f"SERP provider {name!r}: {exc}") from None
    log.info("SERP provider: %s (%s)", provider.name, device)
    return provider


def make_drafter(settings) -> Optional[LLMDrafter]:
    chain = build_chain(settings)
    if not chain.options:
        log.warning("no LLM provider configured (check OPENROUTER_KEY / settings.yaml llm.chain); "
                    "skipping LLM drafting")
        return None
    log.info("LLM chain: %s", " -> ".join(o.label for o in chain.options))
    return LLMDrafter(chain)


def cmd_select(args, settings) -> int:
    if args.source in ("llm", "both") and not args.blogs:
        log.error("--blogs is required with --source %s", args.source)
        return 2
    if args.source == "none" and not args.prompts:
        log.error("--source none needs --prompts")
        return 2
    if args.source != "none" and not args.gsc:
        log.error("--gsc is required with --source %s", args.source)
        return 2
    clusters = load_clusters()
    draft = bool(args.clusters)
    if draft:
        wanted = [k.strip() for k in args.clusters.split(",") if k.strip()]
        every = {c.key: c for c in load_clusters(active_only=False)}
        unknown = [k for k in wanted if k not in every]
        if unknown:
            log.error("unknown cluster %s; programs.yaml has %s", ", ".join(unknown), ", ".join(every))
            return 2
        frozen = [k for k in wanted if every[k].frozen]
        if frozen:
            log.error("%s: frozen core cluster; its prompts are fixed, so there is nothing to draft",
                      ", ".join(frozen))
            return 2
        clusters = [every[k] for k in wanted]
        log.info("draft for %s: CSVs only; the active set and the Prompts tab are left alone",
                 ", ".join(c.name for c in clusters))
    if args.keep_top:
        settings = {**settings, "keep_top": args.keep_top}
    if not draft:
        # select builds the discovery pool only; frozen clusters (the FDE/GenAI core) get no drafts
        frozen = sorted(c.key for c in clusters if c.frozen)
        clusters = [c for c in clusters if not c.frozen]
        if frozen:
            log.info("frozen clusters %s: no discovery drafts", ", ".join(frozen))
        if not clusters:
            log.info("every active cluster is frozen; nothing to select, the Prompts tab is unchanged")
            return 0
    rules = load_brand_rules()
    # with --source none, a GSC export is optional; it still adds GSC matches and demand to scoring
    gsc = load_gsc(Path(args.gsc), clusters) if args.gsc else []
    log.info("source: %s%s; %d GSC queries", args.source, f" + {args.prompts}" if args.prompts else "", len(gsc))
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    # a draft folder isn't a `*run-*` folder, so report and migrate never read it as the latest select
    out_dir = RUNS / f"draft-{stamp}" if draft else run_dir(args.dry_run, stamp)
    writer = CsvWriter(out_dir) if draft else make_writer(args.dry_run, stamp)  # before any paid call

    # GSC first, so when both sources produce the same search the GSC version is the one kept
    candidates = []
    if args.source in ("gsc", "both"):
        candidates += gsc_candidates(gsc, clusters, rules, float(settings.get("dedupe_threshold", 90)),
                                     int(settings.get("max_per_intent_group", 2)))
    if args.prompts:
        # a saved candidates.csv or a manual list: no drafting, but the same dedupe, probe filter and scoring
        loaded = load_prompt_file(Path(args.prompts), clusters)
        tag_brands(loaded, rules)
        if args.no_probe:  # curated list: keep every prompt as-is (still deduped and intent-grouped)
            for c in loaded:
                c.curated = True
        candidates += loaded
    if args.source in ("llm", "both"):
        blogs = [b for b in load_blogs(Path(args.blogs), clusters) if b.cluster is not None]
        log.info("%d blogs in active clusters", len(blogs))
        if args.limit:
            blogs = blogs[:args.limit]
            log.info("--limit %d: drafting for the first %d blogs only", args.limit, len(blogs))
        drafted = []
        drafter = make_drafter(settings)
        if drafter is not None:
            # saved per blog as drafted, before any probe SERP calls, so an interrupted run keeps them
            saved = CandidateLog(out_dir / "candidates.csv")
            log.info("saving drafted candidates to %s", saved.path)
            drafted = draft_candidates(blogs, clusters, drafter, int(settings.get("candidates_per_blog", 4)),
                                       on_drafted=saved.add)
        tag_brands(drafted, rules)
        log.info("%d LLM candidates drafted", len(drafted))
        if not drafted and args.source == "both":
            log.warning("no LLM candidates; continuing with GSC candidates only")
        candidates += drafted

    # a prompt already in the Prompts tab (core, topic_pool or the current discovery pool) isn't drafted again
    store = None if draft or args.dry_run else _store(writer)
    records = store.read_prompts() if store is not None else []
    mirror = json.loads(ACTIVE_PROMPTS.read_text()) if args.dry_run and ACTIVE_PROMPTS.exists() else []
    have = {prompt_key(r["prompt"]): prompt_set_of(r) for r in records + mirror
            if r.get("prompt") and r.get("status") != ROTATED}
    for c in candidates:
        if not c.pre_drop and prompt_key(c.prompt) in have:
            c.pre_drop = f"already in the Prompts tab ({have[prompt_key(c.prompt)]})"

    budget = CallBudget(args.max_serp_calls or int(settings["max_serp_calls"]))
    # probes only ask "is an AI Overview shown?", so one device is enough: the first configured
    provider = None if args.no_probe else make_provider(args, settings, budget, resolve_devices(args, settings)[0])
    decisions = select_prompts(candidates, gsc, clusters, provider, settings)
    kept = [d for d in decisions if d.status == ACTIVE]
    size = int(settings.get("discovery_size", 50))
    if not draft and len(kept) > size:
        for d in sorted(kept, key=lambda d: -d.score)[size:]:
            d.status, d.reason = DROPPED, f"{d.reason[len('kept: '):]} but below the discovery pool size ({size})"
        kept = [d for d in decisions if d.status == ACTIVE]
    log.info("kept %d of %d candidates; %d probe SERP calls", len(kept), len(decisions), budget.used)
    if provider is not None:
        rate = (settings.get("cost_per_check_usd") or {}).get(provider.name)
        record_cost("select", [provider], budget.used, budget.used,
                    None if rate is None else float(rate) * budget.used, store=_store(writer))

    if draft:
        for d in kept:
            d.status = DRAFT
        writer.write_prompts([prompt_row(d) for d in decisions])
        log.info("draft: %d kept, not activated; decisions in %s", len(kept), out_dir / "prompts.csv")
        return 0
    # the new pool replaces last month's: its active rows are kept in the tab as rotated
    today = datetime.now().date().isoformat()
    pool = [dict(zip(PROMPT_HEADERS, prompt_row(d)), **{"prompt set": DISCOVERY, "added": today,
                                                          "last probed": today if d.probed else ""})
            for d in kept]
    for d, r in zip(kept, pool):
        r["score"] = str(d.score)
    log.info("discovery pool: %d prompts (%s)", len(pool),
             ", ".join(f"{k} {v}" for k, v in sorted(Counter(r["cluster"] for r in pool).items())))
    if store is None:  # dry run: CSVs, and the local mirror gets the new pool
        RUNS.mkdir(exist_ok=True)
        ACTIVE_PROMPTS.write_text(json.dumps([p for p in mirror if prompt_set_of(p) != DISCOVERY] + [
            {"prompt": r["prompt"], "cluster": r["cluster"], "source": r["source"], "prompt set": DISCOVERY,
             "prompt type": r["prompt type"]} for r in pool], indent=2))
        writer.write_prompts([prompt_row(d) for d in decisions])
        return 0
    rotated = 0
    for r in records:
        if prompt_set_of(r) == DISCOVERY and r.get("status") == ACTIVE:
            r["status"], r["reason"] = ROTATED, f"rotated out {today}"
            rotated += 1
    records += pool
    store.write_prompts(prompts_rows(records))
    write_active_mirror(records)
    CsvWriter(run_dir(False, stamp)).write_prompts([prompt_row(d) for d in decisions])
    log.info("Prompts tab: %d discovery prompts added, %d rotated out; every decision in %s", len(pool), rotated,
             run_dir(False, stamp) / "prompts.csv")
    return 0


def _store(writer) -> Optional[SheetsWriter]:
    return writer if isinstance(writer, SheetsWriter) else None


def log_cost_estimate(provider: str, checks: int, settings) -> Optional[float]:
    """Log and return the estimated cost in USD, or None if the provider has no rate configured."""
    rate = (settings.get("cost_per_check_usd") or {}).get(provider)
    if rate is None:
        return None
    cost = checks * float(rate)
    log.info("estimated cost: %d checks x $%.3f = $%.2f on %s (retries cost extra)",
             checks, float(rate), cost, provider)
    return cost


def record_cost(command: str, providers: list, checks: int, calls: int, estimate: Optional[float],
                when: Optional[datetime] = None, store: Optional[SheetsWriter] = None) -> None:
    """Append one row per run to runs/cost_log.csv, and to the Sheet's Costs tab when `store` is given.
    `billed usd` is what the provider reported (DataForSEO returns the cost of each call); blank when the
    provider doesn't report it."""
    if not providers or calls == 0:
        return
    when = when or datetime.now()
    spent = [p.spent_usd for p in providers if p.spent_usd is not None]
    billed = f"{sum(spent):.4f}" if spent else ""
    new = not COST_LOG.exists()
    COST_LOG.parent.mkdir(parents=True, exist_ok=True)
    row = [when.strftime("%Y-%m-%d"), when.strftime("%H:%M"), command, providers[0].name,
           " ".join(p.device for p in providers), checks, calls, "" if estimate is None else f"{estimate:.4f}", billed]
    with open(COST_LOG, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(COST_HEADERS)
        w.writerow(row)
    if store is not None:
        store.append_costs([[str(v) for v in row]])
    if billed:
        log.info("billed: $%s on %s", billed, providers[0].name)


def month_credits(provider: str, store: Optional[SheetsWriter], when: datetime) -> int:
    """SERP calls on `provider` in `when`'s calendar month (one call is one credit): the Sheet's Costs tab,
    plus runs/cost_log.csv rows it doesn't have, since a local --dry-run run only logs there."""
    rows = {tuple(r.get(h, "") for h in COST_HEADERS) for r in (store.read_costs() if store is not None else [])}
    if COST_LOG.exists():
        with open(COST_LOG, newline="") as f:
            rows |= {tuple(r.get(h, "") for h in COST_HEADERS) for r in csv.DictReader(f)}
    month = when.strftime("%Y-%m")
    date, name, calls = (COST_HEADERS.index(h) for h in ("date", "provider", "serp calls"))
    return sum(int(float(r[calls] or 0)) for r in rows if r[name] == provider and r[date].startswith(month))


def over_credits(provider: str, planned: int, what: str, settings, store: Optional[SheetsWriter],
                 budget: CallBudget) -> bool:
    """The Bright Data credit guard: True (with an error logged) when `planned` calls x per_prompt would take
    this month past the limit. Otherwise caps `budget` at the credits left, so retries can't either."""
    credits = settings.get("brightdata_credits") or {}
    if provider != "brightdata" or not credits.get("monthly_limit"):
        return False
    limit = int(credits["monthly_limit"])
    needed = math.ceil(planned * float(credits.get("per_prompt", 1.5)))
    used = month_credits("brightdata", store, datetime.now())
    log.info("Bright Data credits: %d used this month; this run needs about %d (%d %s x %s); limit %d",
             used, needed, planned, what, credits.get("per_prompt", 1.5), limit)
    if used + needed > limit:
        log.error("Bright Data credit guard: %d used this month + about %d for this run would pass the "
                  "monthly limit of %d; no %s run, and nothing falls back to DataForSEO. Wait for next "
                  "month, run fewer prompts, or raise brightdata_credits.monthly_limit in settings.yaml",
                  used, needed, limit, what)
        return True
    budget.max_calls = min(budget.max_calls, limit - used)
    return False


def live_blog_rows(settings) -> Optional[list]:
    """Blog rows from the WordPress REST API, or None when it isn't configured or the fetch fails."""
    api = (settings.get("blog_source") or {}).get("wordpress_api")
    if not api:
        return None
    clusters = load_clusters(active_only=False)
    try:
        return blog_rows(api, lambda label: any(c.named(label) for c in clusters),
                         float((settings.get("blog_source") or {}).get("timeout_seconds", 20)))
    except Exception as exc:  # any network or JSON error: the file is the fallback
        log.warning("WordPress blog list not fetched (%s: %s); using the blogs file", type(exc).__name__,
                    str(exc)[:200])
        return None


def acme_blogs(store: Optional[SheetsWriter] = None, path: Optional[Path] = None, settings=None) -> list:
    """Acme blogs, so a hidden google.com/goto reference labelled AcmeHub can be matched to a blog by
    title and gaps mapped to a blog. The live list from WordPress (blog_source in settings.yaml), merged
    with data/private/blogs.csv (or `path`), else the Sheet's Blogs tab (a GitHub Actions runner has no
    data/private/): a blog in the file keeps its primary keyword and editorial cluster, and file blogs no
    longer on WordPress are kept, so past citations still match. The file alone when the fetch fails.
    Empty when there is nothing."""
    path = path or DEFAULT_BLOGS
    clusters = load_clusters(active_only=False)
    base, source = None, ""
    if path.exists():
        with open(path, newline="", encoding="utf-8-sig") as f:
            base, source = list(csv.DictReader(f)), str(path)
    elif store is not None:
        base, source = store.read_blogs(), "the Sheet's Blogs tab"
    live = live_blog_rows(settings if settings is not None else load_settings())
    if live:
        by_url = {normalise_url(r.get("url", "")): r for r in base or [] if r.get("url")}
        rows, known = [], 0
        for r in live:
            old = by_url.pop(normalise_url(r["url"]), None)
            if old is not None:
                known += 1
                r = dict(r, primary_keyword=old.get("primary_keyword", ""),
                         cluster=old.get("cluster") or r["cluster"], seo_title=r["seo_title"] or old.get("seo_title", ""))
            rows.append(r)
        log.info("blogs: %d from WordPress (%d also in %s, %d new); %d only in the file, kept", len(live), known,
                 source or "no blogs file", len(live) - known, len(by_url))
        return blogs_from_rows(rows + list(by_url.values()), clusters)
    if base:
        log.info("blogs: %d from %s", len(base), source)
        return blogs_from_rows(base, clusters)
    log.warning("no blogs file at %s%s and no WordPress list; hidden AcmeHub links can't be matched to a blog "
                "by title", path, " and no Blogs tab in the Sheet" if store is not None else "")
    return []


class CheckSaver:
    """Appends check rows to the writer in batches of `every` as checks complete, so a run cut short (a
    GitHub Actions timeout, Ctrl-C) keeps the checks it paid for. `rows` is every row so far."""

    def __init__(self, writer, every: int = 10):
        self.writer, self.every = writer, max(1, every)
        self.rows: List[List] = []
        self._pending: List[List] = []

    def add(self, row: List) -> None:
        self.rows.append(row)
        self._pending.append(row)
        if len(self._pending) >= self.every:
            self.flush()

    def flush(self) -> None:
        if self._pending:
            self.writer.append_checks(self._pending)
            self._pending = []


def run_checks(prompts: List[dict], provider, when: datetime, raw_dir: Optional[Path] = None, prompt_set: str = "",
               blogs: Sequence = (), fallback=None, on_row=None, workers: int = 1, recheck_attempts: int = 2):
    """One check per prompt on the provider's device, on up to `workers` threads. A check that fails (after
    the provider's own retries) is held back: at the end of the run it is re-checked on the provider, up to
    `recheck_attempts` more fetches (0 skips this), and one still failing then runs once on `fallback`
    (when given; one fallback call at a time); the row's `provider` says which answered. Prompts left when
    the provider's budget runs out are skipped with a warning; a used-up budget leaves a check failed.
    Each row is passed to `on_row` on this thread as soon as it is final: answered checks in prompt order
    during the run, then the held-back ones. If the run is cut short, held-back checks are passed on as
    failed."""
    rows: List[List] = []
    device = provider.device
    skipped = []
    held: dict = {}  # prompt index -> (result, provider that answered), for checks that failed

    def row_for(i: int, result: SerpResult, answered) -> List:
        p = prompts[i]
        if raw_dir is not None and result.raw is not None:
            (raw_dir / f"{device}-{i:03d}.json").write_text(
                json.dumps({"query": p["prompt"], "device": device, "body": result.raw}, indent=2))
        # organic rank is independent of the AI Overview, so match every non-failed check
        m = match_citations(result, blogs) if result.status != STATUS_FAILED else None
        return check_row(when, p["prompt"], p["cluster"], result, m, device=device,
                         prompt_set=p.get("set tag", prompt_set), provider=answered.name,
                         prompt_type=p.get("prompt type", ""))

    def emit_row(row: List) -> None:
        rows.append(row)
        if on_row is not None:
            on_row(row)

    def work(i: int, p: dict):
        try:
            return provider.fetch_ai_overview(p["prompt"])
        except BudgetExceeded:
            return None

    def emit(i: int, result: Optional[SerpResult]) -> None:
        if result is None:
            skipped.append(i)
        elif result.status == STATUS_FAILED:
            held[i] = (result, provider)
        else:
            emit_row(row_for(i, result, provider))

    def recheck(i: int, _):
        try:
            return provider.recheck(prompts[i]["prompt"], recheck_attempts)
        except BudgetExceeded:
            return None

    def emit_recheck(i: int, result: Optional[SerpResult]) -> None:
        if result is not None and result.status != STATUS_FAILED:
            recovered.append(i)
            emit_row(row_for(i, result, provider))
            del held[i]
        elif result is not None:
            held[i] = (result, provider)

    recovered: List[int] = []
    try:
        run_ordered(prompts, work, workers, emit)
        if skipped:
            log.warning("SERP budget used up: %d of %d prompts not checked (%s)", len(skipped), len(prompts), device)
        if held and recheck_attempts > 0:
            failed = sorted(held)
            errors = Counter(held[i][0].error for i in failed)
            log.info("retry pass: re-checking %d failed prompts on %s, up to %d attempts each (%s)", len(failed),
                     provider.name, recheck_attempts, ", ".join(f"{e} {n}" for e, n in errors.most_common()))
            run_ordered(failed, lambda _, i: recheck(i, None), workers, lambda k, r: emit_recheck(failed[k], r))
            log.info("retry pass: %d of %d recovered on %s; %d still failed", len(recovered), len(failed),
                     provider.name, len(held))
        for i in sorted(held):
            result, answered = held[i]
            if fallback is not None:
                log.warning("%s failed for %s (%s); running it on %s", provider.name,
                            query_label(prompts[i]["prompt"]), result.error, fallback.name)
                try:
                    result, answered = fallback.fetch_ai_overview(prompts[i]["prompt"]), fallback
                except BudgetExceeded:
                    log.warning("%s fallback budget (--max-cost) used up; %s stays failed", fallback.name,
                                query_label(prompts[i]["prompt"]))
            del held[i]
            emit_row(row_for(i, result, answered))
    finally:
        for i in sorted(held):  # cut short: the failed checks are still saved, as failed
            emit_row(row_for(i, *held[i]))
    return rows


def log_run_stats(what: str, n: int, started: float, workers: int, providers: Sequence) -> None:
    """Run time, and for Bright Data the first-try success rate and retries used, in the run log."""
    secs = time.monotonic() - started
    log.info("run time %dm%02ds: %d %s on %d worker%s, %.1f s each", secs // 60, secs % 60, n, what, workers,
             "" if workers == 1 else "s", secs / n if n else 0)
    stats = sum((Counter(getattr(p, "stats", {})) for p in providers if p is not None), Counter())
    if stats["queries"]:
        log.info("Bright Data: %d%% answered on the first try (%d of %d); %d retries; %d failed after retries; "
                 "%d retry-pass calls", round(100 * stats["first try"] / stats["queries"]), stats["first try"],
                 stats["queries"], stats["retries"], stats["failed"], stats["recheck calls"])


def workers_for(provider, settings) -> int:
    """Bright Data calls run on `concurrency` workers (settings.yaml); other providers one at a time."""
    return max(1, int(settings.get("concurrency", 1))) if provider.name == "brightdata" else 1


def make_fallback(name: str, settings, budget: CallBudget, device: str):
    """The fallback provider, or None (with a warning) when it can't be built, e.g. missing credentials."""
    try:
        provider = get_provider(name, budget, device=device)
    except ValueError as exc:
        log.warning("no %s fallback: %s", name, exc)
        return None
    log.info("fallback SERP provider: %s (%s)", provider.name, device)
    return provider


def cmd_check(args, settings) -> int:
    writer = None
    if args.prompts:
        # read-only: checking a prompt file never touches active_prompts.json
        prompts = [{"prompt": c.prompt, "cluster": c.cluster, "source": c.source}
                   for c in load_prompt_file(Path(args.prompts), load_clusters())]
        prompt_set = prompt_file_set_id(Path(args.prompts))
    elif not args.dry_run:
        # real runs read the active set from the Sheet's Prompts tab, so a fresh runner has it
        writer = SheetsWriter.from_env()
        prompts = writer.active_prompts()
        if not prompts:
            log.error("no active prompts in the Sheet's Prompts tab; run `select` (without --dry-run) or "
                      "`migrate` first, or pass --prompts")
            return 1
        prompt_set = prompt_set_id(p["prompt"] for p in prompts)
    elif not ACTIVE_PROMPTS.exists():
        log.error("no %s; run `select` first, or pass --prompts", ACTIVE_PROMPTS)
        return 1
    else:
        prompts = json.loads(ACTIVE_PROMPTS.read_text())
        prompt_set = prompt_set_id(p["prompt"] for p in prompts)
    if not args.prompts:
        sets = [s.strip() for s in (args.sets or ",".join(settings.get("check_sets") or [CORE])).split(",") if s.strip()]
        order = {s: i for i, s in enumerate(PROMPT_SETS)}
        prompts = sorted((p for p in prompts if p.get("prompt set", CORE) in sets),
                         key=lambda p: order.get(p.get("prompt set", CORE), 99))  # core first if the budget runs out
        log.info("checking prompt sets: %s", ", ".join(sets))
        # each check is tagged with its set: core by the id of the core prompts, the pools by name
        core_tag = prompt_set_id(p["prompt"] for p in prompts if p.get("prompt set", CORE) == CORE)
        for p in prompts:
            p["set tag"] = core_tag if p.get("prompt set", CORE) == CORE else p["prompt set"]
        prompt_set = core_tag
        for name, n in sorted(Counter(p.get("prompt set", CORE) for p in prompts).items()):
            log.info("  %s: %d prompts", name, n)
    if args.cluster and args.cluster != "all":
        # after the set tags, so a one-cluster run's checks carry the same tags as a full run's
        every = {c.key for c in load_clusters(active_only=False)}
        if args.cluster not in every:
            log.error("unknown cluster %s; programs.yaml has %s", args.cluster, ", ".join(sorted(every)))
            return 2
        prompts = [p for p in prompts if p.get("cluster") == args.cluster]
        log.info("cluster %s: %d prompts (%s)", args.cluster, len(prompts), ", ".join(
            f"{k} {v}" for k, v in sorted(Counter(p.get("prompt set", CORE) for p in prompts).items())) or "none")
        if not prompts:
            log.error("no active prompts in cluster %s; no checks run", args.cluster)
            return 1
    log.info("prompt set: %s (%d prompts)", prompt_set, len(prompts))
    devices = resolve_devices(args, settings)
    budget = CallBudget(args.max_serp_calls or int(settings["max_serp_calls"]))
    planned = len(prompts) * len(devices)
    providers = [make_provider(args, settings, budget, d) for d in devices]
    rates = settings.get("cost_per_check_usd") or {}
    rate = rates.get(providers[0].name)
    # a failed check runs once on the fallback (DataForSEO); --max-cost caps its spend only
    fallback_name = (settings.get("serp_fallback") or {}).get("check")
    fallback_budget = CallBudget(int(settings.get("max_fallback_calls", 10)))
    fallbacks: List = []
    if fallback_name and fallback_name != providers[0].name:
        fb_rate = rates.get(fallback_name)
        cap = int(args.max_cost / float(fb_rate) + 1e-9) if args.max_cost is not None and fb_rate else None
        if cap is not None and cap < fallback_budget.max_calls:
            fallback_budget.max_calls = cap
            log.info("--max-cost $%.2f caps the %s fallback at %d calls", args.max_cost, fallback_name, cap)
        else:
            log.info("%s fallback: at most %d calls this run", fallback_name, fallback_budget.max_calls)
        fallbacks = [make_fallback(fallback_name, settings, fallback_budget, d) for d in devices]
    if over_credits(providers[0].name, planned, "checks", settings,
                    writer if isinstance(writer, SheetsWriter) else _optional_sheet(), budget):
        return 6
    cost = log_cost_estimate(providers[0].name, planned, settings)
    if args.max_cost is not None and cost is not None and cost > args.max_cost:
        log.error("estimated cost $%.2f is over --max-cost $%.2f; no checks run", cost, args.max_cost)
        return 3
    if args.max_cost is not None and rate:
        # retries are billed calls too: the cap becomes a call limit, so they can never push spend past it
        cap_calls = int(args.max_cost / float(rate) + 1e-9)
        if cap_calls < budget.max_calls:
            budget.max_calls = cap_calls
            log.info("--max-cost $%.2f allows %d SERP calls: %d checks + up to %d retries",
                     args.max_cost, cap_calls, planned, max(cap_calls - planned, 0))
    if planned > budget.max_calls:
        log.warning("%d checks (%d prompts x %d devices) but budget is %d calls; later checks will be skipped",
                    planned, len(prompts), len(devices), budget.max_calls)
    now = datetime.now()
    stamp = now.strftime("%Y%m%d-%H%M%S")
    raw_dir = None
    if args.save_raw:
        raw_dir = RUNS / f"raw-{stamp}"
        raw_dir.mkdir(parents=True, exist_ok=True)

    if writer is None:
        writer = make_writer(args.dry_run, stamp)
    blogs = acme_blogs(_store(writer), settings=settings)
    saver = CheckSaver(writer, int(settings.get("save_checks_every", 10)))
    started = time.monotonic()
    used_fallback = [f for f in fallbacks if f is not None]
    try:
        for i, provider in enumerate(providers):
            if budget.remaining <= 0:
                log.warning("SERP budget used up; skipping %s", provider.device)
                continue
            run_checks(prompts, provider, now, raw_dir, prompt_set, blogs, fallbacks[i] if fallbacks else None,
                       on_row=saver.add, workers=workers_for(provider, settings),
                       recheck_attempts=int(settings.get("recheck_attempts", 2)))
    except BaseException:
        # cut short: keep the checks and the cost rows of the calls already paid for
        log.error("check run interrupted after %d checks; saving them", len(saver.rows))
        saver.flush()
        _record_check_costs(saver.rows, providers, used_fallback, fallback_name, budget, fallback_budget, rates,
                            _store(writer))
        raise
    saver.flush()
    rows = saver.rows
    # the Summary tab is a headline: the discovery pool stays out of it
    p_col = CHECK_HEADERS.index("prompt set")
    writer.write_summary(summarise([r for r in writer.read_checks() if r[p_col] != DISCOVERY]))
    if isinstance(writer, SheetsWriter):
        try:
            rebuild_looker(writer)
        except Exception as exc:  # the checks are saved; a dashboard tab shouldn't fail the run
            log.error("LookerData not rebuilt (%s: %s); run `rebuild-looker`", type(exc).__name__, exc)
    col = CHECK_HEADERS.index("check status")
    counts = {s: sum(r[col] == s for r in rows) for s in ("ok", "incomplete", "no_aio", "failed")}
    n_fallback = sum(r[CHECK_HEADERS.index("provider")] == fallback_name for r in rows) if used_fallback else 0
    log_run_stats("checks", len(rows), started, workers_for(providers[0], settings), providers)
    log.info("%d checks %s; %d SERP calls on %s; %d fell back to %s (%d calls)", len(rows), counts, budget.used,
             providers[0].name, n_fallback, fallback_name or "-", fallback_budget.used if used_fallback else 0)
    _record_check_costs(rows, providers, used_fallback, fallback_name, budget, fallback_budget, rates, _store(writer))
    if not rows or counts["failed"] == len(rows):
        log.error("no check succeeded (%d of %d failed); see the error column", counts["failed"], len(rows))
        return 5
    return 0


def _record_check_costs(rows, providers, used_fallback, fallback_name, budget, fallback_budget, rates, store) -> None:
    """A cost row for the provider, and one for the fallback when it was used. The estimate covers every
    call made, retries included."""
    n_fallback = sum(r[CHECK_HEADERS.index("provider")] == fallback_name for r in rows) if used_fallback else 0
    rate = rates.get(providers[0].name)
    record_cost("check", providers, len(rows) - n_fallback, budget.used,
                None if rate is None else float(rate) * budget.used, store=store)
    if used_fallback:
        fb_rate = rates.get(fallback_name)
        record_cost("check", used_fallback, n_fallback, fallback_budget.used,
                    None if fb_rate is None else float(fb_rate) * fallback_budget.used, store=store)


def _optional_sheet() -> Optional[SheetsWriter]:
    """The Sheet when it's configured and reachable, else None (probe and a dry-run check still work offline)."""
    if not sheets_configured():
        return None
    try:
        return SheetsWriter.from_env()
    except Exception as exc:  # a spot check shouldn't fail because the Sheet is unreachable
        log.warning("Sheet not reachable (%s); using the local cost log only", type(exc).__name__)
        return None


def write_active_mirror(records: List[dict]) -> None:
    """runs/active_prompts.json mirrors the Sheet's active rows, for local --dry-run checks."""
    RUNS.mkdir(exist_ok=True)
    ACTIVE_PROMPTS.write_text(json.dumps(
        [{"prompt": r["prompt"], "cluster": r.get("cluster", ""), "source": r.get("source", ""),
          "prompt set": r.get("prompt set") or CORE, "prompt type": r.get("prompt type") or prompt_type_for(r.get("intent", ""))}
         for r in records if r.get("status") == ACTIVE], indent=2))


def probe_due(args, settings, store: SheetsWriter, records: List[dict], due: List[dict], command: str) -> int:
    """Probe `due` Prompts rows on the probe provider (Bright Data), save every outcome to the Prompts tab
    even if the run is cut short, and log the counts per cluster."""
    budget = CallBudget(args.max_serp_calls or int(settings["max_serp_calls"]))
    provider = make_provider(args, settings, budget, "desktop")
    if over_credits(provider.name, len(due), "probes", settings, store, budget):
        return 6
    started = time.monotonic()
    try:
        outcome = probe_records(due, provider, workers=workers_for(provider, settings))
    finally:
        store.write_prompts(prompts_rows(records))
        write_active_mirror(records)
        rate = (settings.get("cost_per_check_usd") or {}).get(provider.name)
        record_cost(command, [provider], len(due), budget.used, None if rate is None else float(rate) * budget.used,
                    store=store)
    log_run_stats("probes", len(due), started, workers_for(provider, settings), [provider])
    log.info("probed %d: %d active (AI Overview), %d inactive (no_aio), %d failed, %d not probed; %d SERP calls",
             len(due), outcome["active"], outcome["no_aio"], outcome["failed"], outcome["not probed"], budget.used)
    by_cluster: dict = {}
    for r in due:
        by_cluster.setdefault(r["cluster"], Counter())[r["status"]] += 1
    for cluster, n in sorted(by_cluster.items()):
        log.info("  %-12s %s", cluster, ", ".join(f"{k} {v}" for k, v in sorted(n.items())))
    return 0


def rebuild_looker(store: SheetsWriter) -> dict:
    """Rewrite the LookerData tab from Checks and Prompts as plain values; returns its totals."""
    rows = looker_rows(store.read_check_records(), store.read_prompts())
    store.write_looker_data(rows)
    totals = looker_totals(rows)
    log.info("LookerData: %d rows; blog cited %d, acme or hub cited %d, probable blog %d", totals["rows"],
             totals["blog cited"], totals["acme or hub cited"], totals["probable blog"])
    return totals


def cmd_rebuild_looker(args, settings) -> int:
    """Rebuild LookerData now, and compare its totals with the formula Looker tab (read-only)."""
    store = SheetsWriter.from_env()
    totals = rebuild_looker(store)
    looker = store.read_looker_tab()
    if looker is None:
        log.info("no Looker tab to compare with")
        return 0
    theirs = looker_totals([r for r in looker[1:] if any(r)])
    diffs = [k for k in totals if totals[k] != theirs[k]]
    for k in totals:
        log.info("  %-20s LookerData %5d   Looker %5d%s", k, totals[k], theirs[k], "   <- differs" if k in diffs else "")
    if diffs:
        log.warning("LookerData and the Looker tab differ on: %s", ", ".join(diffs))
    else:
        log.info("LookerData matches the Looker tab")
    return 0


def log_funnel_counts(records: List[dict], what: str) -> None:
    """Prompts per funnel stage (overrides included), all rows and the active ones."""
    labels = [(funnel_for(r["prompt"], r.get("funnel override", "")), r.get("status") == ACTIVE)
              for r in records if r.get("prompt")]
    every, active = Counter(f[0] for f, _ in labels), Counter(f[0] for f, a in labels if a)
    overrides = sum(f[1] == OVERRIDE_RULE for f, _ in labels)
    log.info("%s: %d prompts by funnel stage%s", what, len(labels),
             f" ({overrides} set by funnel override)" if overrides else "")
    for stage in FUNNEL_STAGES:
        log.info("  %s %4d   (%d active)", stage, every[stage], active[stage])


def log_brand_counts(records: List[dict], what: str) -> None:
    """Prompts per brand (overrides included), all rows and the active ones."""
    labels = [(brand_for(r["prompt"], r.get("brand override", "")), r.get("status") == ACTIVE)
              for r in records if r.get("prompt")]
    every, active = Counter(b for b, _ in labels), Counter(b for b, a in labels if a)
    overrides = sum(1 for r in records if r.get("prompt") and str(r.get("brand override", "")).strip().lower() in BRANDS)
    log.info("%s: %d prompts by brand%s", what, len(labels), f" ({overrides} set by brand override)" if overrides else "")
    for brand in BRANDS:
        log.info("  %-11s %4d   (%d active)", brand, every[brand], active[brand])


def cmd_classify_funnel(args, settings) -> int:
    """Fill `funnel` and `funnel rule` for every Prompts row (labels only: no prompt is added, changed or probed,
    and Checks is not touched), then rebuild LookerData so it carries the stage."""
    return relabel(args, log_funnel_counts)


def cmd_classify_brand(args, settings) -> int:
    """Fill `brand` for every Prompts row from config/brands.yaml (labels only, like classify-funnel), then
    rebuild LookerData so it carries the brand."""
    return relabel(args, log_brand_counts)


def relabel(args, log_counts) -> int:
    """Rewrite the Prompts tab as it is (prompts_rows works the labels out again) and rebuild LookerData."""
    store = SheetsWriter.from_env()
    records = store.read_prompts()
    log_counts(records, "Prompts tab")
    if args.dry_run:
        log.info("dry run: the Prompts tab is unchanged")
        return 0
    store.write_prompts(prompts_rows(records))
    rebuild_looker(store)
    return 0


def cmd_reprobe(args, settings) -> int:
    """Monthly: probe candidates, and inactive no_aio prompts last probed 4+ weeks ago."""
    store = SheetsWriter.from_env()
    records = store.read_prompts()
    today = datetime.now().date()
    due = [r for r in records if r.get("prompt") and due_for_probe(r, today, 0 if args.all else REPROBE_DAYS)]
    if args.set:
        due = [r for r in due if (r.get("prompt set") or CORE) == args.set]
    log.info("%d prompts due for a probe", len(due))
    if args.dry_run or not due:
        return 0
    return probe_due(args, settings, store, records, due, "reprobe")


def cmd_refresh_topics(args, settings) -> int:
    """Monthly: re-derive the topic prompts of the blogs already in the topic pool from GSC (the API when
    GSC_SITE_URL is set, else an export by query and page), probe the new ones, and retire stale ones."""
    from tracker.prompts.topics import (blog_slug, gsc_rows_from_api, gsc_rows_from_csv, pool_blog_slugs,
                                        retire_stale, topic_candidates)
    store = SheetsWriter.from_env()
    site = os.environ.get("GSC_SITE_URL", "").strip()
    try:
        if site and not args.gsc:
            rows = gsc_rows_from_api(site, os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", ""))
            log.info("GSC API: %d query x page rows for %s", len(rows), site)
        else:
            path = Path(args.gsc) if args.gsc else ROOT / "data/private/gsc.csv"
            rows = gsc_rows_from_csv(path)
            log.info("%s: %d query x page rows", path, len(rows))
    except ValueError as exc:
        log.error("%s; set GSC_SITE_URL to use the Search Console API, or pass --gsc", exc)
        return 2
    records = store.read_prompts()
    # only blogs already in the pool (a live topic prompt); new blogs come in through refresh-topic-pool
    in_pool = pool_blog_slugs(records, include_retired=False)
    blogs = [b for b in acme_blogs(store, Path(args.blogs) if args.blogs else None, settings=settings)
             if b.url and blog_slug(b.url) in in_pool]
    log.info("refreshing %d blogs already in the topic pool", len(blogs))
    new = topic_candidates(rows, blogs, load_brand_rules(),
                           [r["prompt"] for r in records if r.get("prompt") and r.get("status") != ROTATED])
    retired = retire_stale(records, store.read_check_records())
    log.info("topic pool: %d new topic prompts (%s); %d retired after 2 months with no AI Overview or citation",
             len(new), ", ".join(f"{k} {v}" for k, v in sorted(Counter(r["cluster"] for r in new).items())) or "-",
             len(retired))
    if args.dry_run:
        for r in new:
            log.info("  new: %s (%s)", query_label(r["prompt"]), r["cluster"])
        log.info("dry run: the Prompts tab is unchanged")
        return 0
    records += new
    if not new:
        store.write_prompts(prompts_rows(records))
        write_active_mirror(records)
        return 0
    return probe_due(args, settings, store, records, new, "refresh-topics")


def gsc_access_error(exc: Exception) -> str:
    """Why a Search Console call failed for lack of access, or "" for any other failure."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status in (401, 403, 404) or "insufficient permission" in str(exc).lower():
        return f"HTTP {status}" if status else "insufficient permission"
    return ""


def cmd_refresh_topic_pool(args, settings) -> int:
    """Monthly: add a topic prompt for each blog not yet in the topic pool (its best Search Console query over
    the last 28 days), at most topic_pool_new_per_run, then probe them. Skips until Search Console access is
    set up for the service account."""
    from tracker.prompts.topics import POOL_WINDOW_DAYS, gsc_rows_from_api, new_blog_topics
    site = os.environ.get("GSC_SITE_URL", "").strip()
    service_account = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "")
    if not site or not service_account:
        log.warning("refresh-topic-pool skipped: Search Console access isn't set up yet. Set GSC_SITE_URL (e.g. "
                    "https://www.acmehub.example/acme/blog/) and add the service account in "
                    "GOOGLE_SERVICE_ACCOUNT_JSON (its client_email) as a user on that Search Console property")
        return 0
    try:
        rows = gsc_rows_from_api(site, service_account, days=POOL_WINDOW_DAYS)
    except Exception as exc:
        why = gsc_access_error(exc)
        if not why:
            raise
        log.warning("refresh-topic-pool skipped: the service account can't read Search Console for %s (%s). Add "
                    "its client_email (from GOOGLE_SERVICE_ACCOUNT_JSON) as a user on the property, in Search "
                    "Console > Settings > Users and permissions", site, why)
        return 0
    log.info("GSC API: %d query x page rows for %s, last %d days", len(rows), site, POOL_WINDOW_DAYS)
    store = SheetsWriter.from_env()
    records = store.read_prompts()
    cap = args.max_new if args.max_new is not None else int(settings.get("topic_pool_new_per_run", 20))
    found = new_blog_topics(rows, acme_blogs(store, settings=settings), load_brand_rules(), records, cap)
    new = found["new"]
    log.info("%d blogs not in the topic pool yet; %d have a query that qualifies: %d new (cap %d), %d over the "
             "cap, %d left out as near-duplicates of a core prompt", len(found["blogs"]),
             len(new) + len(found["over cap"]) + len(found["core duplicates"]), len(new), cap,
             len(found["over cap"]), len(found["core duplicates"]))
    if found["over cap"]:
        log.info("%d over the cap carry over to next month's run", len(found["over cap"]))
    per = float((settings.get("brightdata_credits") or {}).get("per_prompt", 1.5))
    log.info("credit cost: %d probes x %s = about %d Bright Data credits", len(new), per, math.ceil(len(new) * per))
    for r in new:
        log.info("  new: %s (%s; %s)", query_label(r["prompt"]), r["cluster"], r["source inputs"])
    if args.dry_run or not new:
        log.info("%sthe Prompts tab is unchanged", "dry run: " if args.dry_run else "nothing to add; ")
        return 0
    records += new
    return probe_due(args, settings, store, records, new, "refresh-topic-pool")


def log_curate_credits(args, settings, added: List[dict]) -> None:
    """The Bright Data credits for probing the new prompts now, and for checking them in each scheduled run
    once active (when their set is in check_sets)."""
    per = float((settings.get("brightdata_credits") or {}).get("per_prompt", 1.5))
    probes = 0 if args.no_probe else len(added)
    log.info("credit cost: %d probes x %g = about %d Bright Data credits now", probes, per, math.ceil(probes * per))
    if args.set in (settings.get("check_sets") or [CORE]):
        log.info("then up to %d checks x %g = about %d credits per scheduled check run (twice a week), for those "
                 "that turn active", len(added), per, math.ceil(len(added) * per))


def cmd_curate(args, settings) -> int:
    """Append a curated prompt file to a prompt set in the Prompts tab, then probe the new prompts: an AI
    Overview activates one, none makes it inactive (no_aio)."""
    new = read_prompt_file(Path(args.file), load_clusters(active_only=False), args.set)
    store = SheetsWriter.from_env()
    records = store.read_prompts()
    added, skipped = append_new(records, new)
    dupes: list = []
    if args.set == LISTICLES:
        added, dupes = near_duplicates(records, added, keep=args.keep or ())
    log.info("%s: %d prompts for %s; %d new, %d already in the Prompts tab%s", args.file, len(new), args.set,
             len(added), len(skipped), f", {len(dupes)} near-duplicates of a tracked prompt" if args.set == LISTICLES else "")
    for prompt, match in dupes:
        log.info("  skipped: %s (near-duplicate of %s)", query_label(prompt), query_label(match))
    for cluster, n in sorted(Counter(r["cluster"] for r in added).items()):
        log.info("  %s: %d new", cluster, n)
    if added:
        log_funnel_counts(added, "new prompts")
        log_brand_counts(added, "new prompts")
    log_curate_credits(args, settings, added)
    if args.dry_run:
        log.info("dry run: the Prompts tab is unchanged")
        return 0
    records += added
    if args.no_probe or not added:
        store.write_prompts(prompts_rows(records))
        write_active_mirror(records)
        return 0
    return probe_due(args, settings, store, records, added, "curate")


def cmd_probe(args, settings) -> int:
    budget = CallBudget(3)
    provider = make_provider(args, settings, budget, resolve_devices(args, settings)[0])
    result: SerpResult = provider.fetch_ai_overview(args.query)
    rate = (settings.get("cost_per_check_usd") or {}).get(provider.name)
    record_cost("probe", [provider], 1, budget.used, None if rate is None else float(rate) * budget.used,
                store=_optional_sheet())
    if args.save:
        Path(args.save).write_text(json.dumps(result.raw, indent=2))
    m = match_citations(result, acme_blogs())
    print(f"status: {result.status}  shown: {result.shown}  error: {result.error or '-'}")
    for r in result.references:
        print(f"  [{r.position}] {r.url}" + (f"  ({r.source})" if "google.com/goto" in r.url else ""))
    for pg in m.our_pages:
        print(f"  ours #{pg.position}: {pg.name} ({pg.site}, {pg.match}; AIO title: {pg.title or '-'})")
    print(f"acme cited: {m.acme_cited} (pos {m.position})  probable: {m.acme_probable}  "
          f"brand cited: {m.brand_cited}  "
          f"organic rank: {m.organic_rank} ({m.rank_match or 'not found'})")
    return 0


DASHBOARD = ROOT / "dashboard"
DEFAULT_BLOGS = ROOT / "data/private/blogs.csv"


def cmd_report(args, settings) -> int:
    from tracker.report import build_report, load_runs, load_sheet, render

    clusters = load_clusters(active_only=False)
    if args.sample:
        from tracker.report.sample import sample_inputs

        inputs, blogs = sample_inputs()
        out = render(build_report(inputs, clusters, blogs, sample=True),
                     Path(args.out) if args.out else DASHBOARD / "sample.html")
        log.info("sample dashboard (fake data): %s", out)
        return 0
    local = args.dry_run or bool(args.runs)
    if not local and not sheets_configured():
        log.warning("SHEET_ID / GOOGLE_SERVICE_ACCOUNT_JSON not set; reading runs/ instead of the Sheet")
        local = True
    store = None if local else SheetsWriter.from_env()
    blogs = acme_blogs(store, Path(args.blogs) if args.blogs else None)
    inputs = load_runs(Path(args.runs) if args.runs else RUNS) if local else load_sheet(store)
    if not inputs.checks:
        log.warning("no checks in %s yet; the dashboard will be mostly empty",
                    (args.runs or RUNS) if local else "the Sheet")
    data = build_report(inputs, clusters, blogs)
    out = render(data, Path(args.out) if args.out else DASHBOARD / "index.html")
    log.info("dashboard: %s (%d checks, %d prompts, %d gaps, %d wins)", out, data["kpis"]["checks"],
             len(data["prompts"]), len(data["gaps"]), len(data["wins"]))
    return 0


def cmd_migrate(args, settings) -> int:
    """One-time import of runs/ into the Sheet: the active set (Prompts tab), every check of a real run
    (test runs left out; untagged runs tagged with their set), the cost log and the blogs file.
    Safe to re-run: checks and cost rows already in the Sheet are skipped."""
    from tracker.report import load_runs, real_checks

    runs = Path(args.runs) if args.runs else RUNS
    inputs = load_runs(runs)
    if not inputs.active:
        log.error("no %s to import", runs / "active_prompts.json")
        return 1
    clusters = {p["prompt"]: p for p in json.loads((runs / "active_prompts.json").read_text())}
    # the latest select's decisions, with status following active_prompts.json (what check actually ran)
    prompt_rows, seen = [], set()
    for r in inputs.prompts:
        status = "active" if r["prompt"] in clusters else ("dropped" if r.get("status") == "active" else r.get("status", ""))
        prompt_rows.append([status if h == "status" else r.get(h, "") for h in PROMPT_HEADERS])
        seen.add(r["prompt"])
    for p, c in clusters.items():
        if p not in seen:
            prompt_rows.append([{"prompt": p, "cluster": c.get("cluster", ""), "source": c.get("source", ""),
                                 "status": "active", "reason": "imported from active_prompts.json"}.get(h, "")
                                for h in PROMPT_HEADERS])
    checks, excluded = real_checks(inputs)
    blogs_path = Path(args.blogs) if args.blogs else DEFAULT_BLOGS
    blogs = [[b.title, b.primary_keyword, b.url, b.seo_title, b.cluster_label] for b in load_blogs(blogs_path, load_clusters(active_only=False))] \
        if blogs_path.exists() else []
    log.info("runs/: %d active prompts (%d Prompts rows), %d checks of real runs, %d cost rows, %d blogs",
             len(clusters), len(prompt_rows), len(checks), len(inputs.costs), len(blogs))
    for o in excluded:
        log.info("left out: %s, %d checks (%s)", o["checked_at"], o["checks"], o["why"])
    if args.dry_run:
        log.info("dry run: nothing written to the Sheet")
        return 0

    store = SheetsWriter.from_env()
    key = lambda r: (r.get("date"), r.get("time"), r.get("prompt"), r.get("device", ""))
    have = {key(r) for r in store.read_check_records()}
    new_checks = [[r.get(h, "") for h in CHECK_HEADERS] for r in checks if key(r) not in have]
    have_costs = {tuple(r.get(h, "") for h in COST_HEADERS) for r in store.read_costs()}
    new_costs = [row for row in ([r.get(h, "") for h in COST_HEADERS] for r in inputs.costs)
                 if tuple(row) not in have_costs]
    store.write_prompts(prompts_rows([dict(zip(PROMPT_HEADERS, r)) for r in prompt_rows]))
    store.append_checks(new_checks)
    store.append_costs(new_costs)
    if blogs:
        store.write_blogs(blogs)
    store.write_summary(summarise(store.read_checks()))
    log.info("Sheet: Prompts replaced (%d rows); %d checks and %d cost rows added (%d and %d already there)%s",
             len(prompt_rows), len(new_checks), len(new_costs), len(checks) - len(new_checks),
             len(inputs.costs) - len(new_costs), f"; Blogs tab: {len(blogs)} blogs" if blogs else "")
    return 0


def cmd_rematch(args, settings) -> int:
    """Re-match every Checks row that has a saved raw response (G-W), un-cite rows whose only citation was an
    unverifiable similarity match, and fill U-W for the rest. No SERP calls."""
    from tracker import rematch

    store = SheetsWriter.from_env()
    records = store.read_check_records()
    responses = rematch.saved_responses(Path(args.runs) if args.runs else RUNS)
    updates = rematch.plan(records, responses, acme_blogs(store))
    after = [dict(r, **new) for r, (_, new, _) in zip(records, updates)]
    modes = Counter(mode for _, _, mode in updates)
    log.info("%d Checks rows: %d re-matched from a saved response (G-W), %d unverifiable title citations "
             "un-cited (G-I, T-W), %d filled in from what they recorded (U-W)", len(records), modes[rematch.FULL],
             modes[rematch.UNVERIFIED], modes[rematch.FILL])
    for n, new, mode in updates:
        if mode == rematch.FILL:
            continue
        old = records[n - 2]
        changed = [f"{h}: {old.get(h, '') or '-'} -> {new[h] or '-'}" for h in rematch.REMATCHED
                   if h in new and old.get(h, "") != new[h] and h not in ("our pages", "aio source title")]
        if changed and changed != ["match method: - -> none"]:  # a newly recorded "none" isn't worth a line
            log.info("row %d (%s %s %s, %s): %s", n, old["date"], old["time"], query_label(old["prompt"]), mode,
                     "; ".join(changed))
    before_n, after_n = rematch.summarise_wins(records), rematch.summarise_wins(after)
    for label, c in (("before", before_n), ("after", after_n)):
        log.info("%s: %d verified, %d probable, %d domain only (ok checks citing Acme / AcmeHub)", label,
                 c["verified"], c["probable"], c["domain_only"])
    if args.dry_run:
        log.info("dry run: nothing written to the Sheet")
        return 0
    store.update_checks(rematch.ranges(updates))
    store.write_summary(summarise(store.read_checks()))
    log.info("Sheet updated: %s", ", ".join(f"{v} {k}" for k, v in sorted(modes.items())))
    return 0


def cmd_seo_titles(args, settings) -> int:
    """Read-only: fetch each Acme blog page's <title> into the blogs CSV's seo_title column."""
    from tracker.config.seo_titles import update_blogs_csv

    path = Path(args.blogs) if args.blogs else DEFAULT_BLOGS
    if not path.exists():
        log.error("no blogs file at %s", path)
        return 1
    counts = update_blogs_csv(path, refresh=args.refresh, delay=args.delay)
    log.info("seo titles in %s: %d fetched, %d not found, %d already set, %d rows not a Acme blog URL",
             path, counts["fetched"], counts["missing"], counts["kept"], counts["skipped"])
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tracker", description="AI Overview citation tracker (Acme)")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--provider", choices=PROVIDERS, help="override SERP_PROVIDER")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("select", help="draft, filter and score prompts")
    s.add_argument("--blogs", help="CSV: title, primary_keyword, url (needed unless --source gsc)")
    s.add_argument("--gsc", help="CSV: query, impressions (or raw GSC export); optional with --source none")
    s.add_argument("--source", choices=("gsc", "llm", "both", "none"), default="both",
                   help="candidate sources: real GSC queries, LLM drafts per blog, both (default), or none "
                        "(only --prompts)")
    s.add_argument("--prompts", help="CSV of candidates to add (prompt, cluster; optional source, intent), e.g. a "
                                     "saved candidates.csv or manual prompts; combinable with --source")
    s.add_argument("--no-probe", action="store_true", help="skip probe SERP calls")
    s.add_argument("--limit", type=int, help="draft for only the first N blogs in active clusters (quick tests)")
    s.add_argument("--clusters", help="comma-separated cluster keys, active or not (e.g. aiops,quantum): a draft "
                                      "run that writes CSVs under runs/ and never changes the active set")
    s.add_argument("--keep-top", type=int, help="prompts to keep; overrides settings.yaml keep_top")

    c = sub.add_parser("check", help="check active prompts once")
    c.add_argument("--save-raw", action="store_true", help="save raw SERP JSON under runs/")
    c.add_argument("--sets", help="comma-separated prompt sets to check (core, topic_pool, listicles, discovery); default "
                                  "check_sets in settings.yaml")
    c.add_argument("--cluster", default="all", help="check only this cluster's prompts (a programs.yaml key, "
                                                    "e.g. fde), in every set checked; default all")
    c.add_argument("--max-cost", type=float, help="abort before any SERP call if the estimated cost (USD) is "
                                                   "over this")
    c.add_argument("--prompts", help="CSV (prompt, cluster) to check instead of runs/active_prompts.json, "
                                     "which is left untouched")

    for sp in (s, c):
        sp.add_argument("--dry-run", action="store_true", help="write CSVs under runs/, not Sheets")
        sp.add_argument("--max-serp-calls", type=int, help="cost guard; overrides settings.yaml")

    pr = sub.add_parser("probe", help="fetch one query and print the parsed result")
    pr.add_argument("query")
    pr.add_argument("--save", help="write the raw response JSON to this path")

    rp = sub.add_parser("report", help="build the static dashboard from the Sheet (or runs/ with --dry-run)")
    rp.add_argument("--out", help="output HTML (default: dashboard/index.html, or dashboard/sample.html)")
    rp.add_argument("--sample", action="store_true", help="render fake data, for screenshots; reads nothing")
    rp.add_argument("--dry-run", action="store_true", help="read runs/ CSVs instead of the Sheet")
    rp.add_argument("--runs", help="read select/check outputs from this folder instead of the Sheet")
    rp.add_argument("--blogs", help="blogs CSV for mapping gaps to a Acme blog (default: data/private/blogs.csv)")

    mg = sub.add_parser("migrate", help="one-time: import the active set and real checks from runs/ into the Sheet")
    mg.add_argument("--dry-run", action="store_true", help="only log what would be imported")
    mg.add_argument("--runs", help="folder to import (default: runs/)")
    mg.add_argument("--blogs", help="blogs CSV for the Blogs tab (default: data/private/blogs.csv)")

    cu = sub.add_parser("curate", help="append a curated prompt file to a prompt set in the Prompts tab")
    cu.add_argument("file", help="CSV: prompt, cluster, intent, source, brand_tag, ... or a blog topic pool "
                                 "(cluster, blog_slug, top_query, ...)")
    cu.add_argument("--set", choices=[s for s in PROMPT_SETS if s != "discovery"], default=CORE,
                    help="prompt set to add to (default core)")
    cu.add_argument("--dry-run", action="store_true", help="only log what would be added")
    cu.add_argument("--no-probe", action="store_true", help="add as candidates; `reprobe` probes them later")
    cu.add_argument("--keep", action="append", metavar="PROMPT",
                    help="listicles: add this prompt even if it reads like a near-duplicate of a tracked one "
                         "(a different search); repeatable")
    rp2 = sub.add_parser("reprobe", help="monthly: probe candidates and inactive no_aio prompts (4+ weeks old)")
    rp2.add_argument("--set", choices=PROMPT_SETS, help="only this prompt set")
    rp2.add_argument("--all", action="store_true", help="every inactive no_aio prompt, however recent")
    rp2.add_argument("--dry-run", action="store_true", help="only log how many are due")
    rt = sub.add_parser("refresh-topics", help="monthly: re-derive the topic prompts of blogs already in the "
                                               "topic pool from GSC, probe new ones, retire stale ones")
    rt.add_argument("--gsc", help="GSC export by query and page (query, page, impressions, position); default: the "
                                  "Search Console API when GSC_SITE_URL is set, else data/private/gsc.csv")
    rt.add_argument("--blogs", help="blogs CSV (default: data/private/blogs.csv, else the Blogs tab)")
    rt.add_argument("--dry-run", action="store_true", help="only log what would change")
    tp = sub.add_parser("refresh-topic-pool", help="monthly: add the best 28-day GSC query of each blog not in the "
                                                   "topic pool yet (at most 20), then probe them")
    tp.add_argument("--max-new", type=int, help="most new prompts this run; overrides topic_pool_new_per_run")
    tp.add_argument("--dry-run", action="store_true", help="only log what would be added and the credit cost")
    for sp in (cu, rp2, rt, tp):
        sp.add_argument("--max-serp-calls", type=int, help="cost guard; overrides settings.yaml")

    sub.add_parser("rebuild-looker", help="rewrite the LookerData tab (plain values for the dashboard) from the "
                                          "Sheet; also runs at the end of every check")
    cf = sub.add_parser("classify-funnel", help="fill funnel and funnel rule for every Prompts row (a funnel override "
                                                "wins), print the counts per stage, rebuild LookerData")
    cf.add_argument("--dry-run", action="store_true", help="only print the counts")
    cb = sub.add_parser("classify-brand", help="fill brand (own / partner / competitor / non-branded, from "
                                               "config/brands.yaml; a brand override wins) for every Prompts row, "
                                               "print the counts, rebuild LookerData")
    cb.add_argument("--dry-run", action="store_true", help="only print the counts")

    rm = sub.add_parser("rematch", help="re-match Sheet checks that have a saved raw response (no SERP calls)")
    rm.add_argument("--dry-run", action="store_true", help="only log what would change")
    rm.add_argument("--runs", help="folder with raw-*/ responses (default: runs/)")

    st = sub.add_parser("seo-titles", help="read-only: store each blog page's <title> as seo_title in blogs.csv")
    st.add_argument("--blogs", help="blogs CSV to update (default: data/private/blogs.csv)")
    st.add_argument("--refresh", action="store_true", help="re-fetch titles that are already set")
    st.add_argument("--delay", type=float, default=0.5, help="seconds between page requests (default 0.5)")

    # also accepted after the command name; SUPPRESS keeps a value given before it
    for sp in (s, c, pr, cu, rp2, rt, tp):
        sp.add_argument("--provider", choices=PROVIDERS, default=argparse.SUPPRESS,
                        help="SERP provider for this run; overrides SERP_PROVIDER")
        sp.add_argument("--device", action="append", choices=DEVICES,
                        help="device for this run, repeatable (check runs each); overrides `devices` in "
                             "settings.yaml. select probes and probe use the first")
    return p


def _terminated(signum, frame):
    # SIGTERM (a cancelled or timed-out GitHub Actions job) unwinds like Ctrl-C, so check saves its rows
    raise SystemExit(128 + signum)


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    signal.signal(signal.SIGTERM, _terminated)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")
    load_dotenv()
    settings = load_settings()
    try:
        return {"select": cmd_select, "check": cmd_check, "probe": cmd_probe,
                "report": cmd_report, "migrate": cmd_migrate,
                "seo-titles": cmd_seo_titles,
                "rematch": cmd_rematch, "curate": cmd_curate, "reprobe": cmd_reprobe,
                "refresh-topics": cmd_refresh_topics, "rebuild-looker": cmd_rebuild_looker,
                "classify-funnel": cmd_classify_funnel, "classify-brand": cmd_classify_brand,
                "refresh-topic-pool": cmd_refresh_topic_pool}[args.cmd](args, settings)
    except ProviderError as exc:
        log.error("%s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
