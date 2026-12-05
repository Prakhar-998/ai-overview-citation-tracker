# Acme AI Overview Citation Tracker

Tracks how often Google AI Overviews cite Acme blog pages (`acmehub.example/acme/blog/`)
for high-intent (BOFU) searches in India. It uses real Google results from a SERP API, not an
LLM pretending to be Google.

**Status: prototype.** The aim is to prove two things: that AI Overview citations can be fetched and
parsed reliably for Google India, and that an automatic prompt layer can choose useful searches
without junk.

## How it works

```
blogs.csv + gsc.csv + config/programs.yaml
        │
        ▼
 select ── candidates from two sources (--source gsc | llm | both, default both):
             gsc: real GSC queries in an active cluster with a BOFU term (no LLM, always works)
             llm: ~4 BOFU searches drafted per blog, to find searches we don't appear for yet
        ── code filter: keep only if it matches a real GSC query OR one probe shows an AI Overview
        ── merge, dedupe across sources, score (intent, GSC demand, AIO presence, program weight),
           keep top 50
        ── writes the Prompts tab + runs/active_prompts.json
        │
        ▼
 check  ── one SERP call per active prompt in the Prompts tab (google.com, India, English, desktop)
        ── match references: Acme cited? position? other brand pages? competitors?
        ── appends to the Checks tab, rebuilds the Summary tab
        │      (Mon + Thu on GitHub Actions; the Sheet keeps the history)
        ▼
 report ── dashboard/index.html from the Sheet
```

Run `check` twice a day at different times. Each check gets one status:

| Status | Meaning | In citation rate? |
|---|---|---|
| `ok` | AI Overview shown, sources parsed | yes |
| `incomplete` | AI Overview shown, but its sources loaded too late to capture (`check` retries once; `select` probes don't) | no |
| `no_aio` | SERP loaded, no AI Overview | n/a |
| `failed` | request or parse failed | no (left out of every rate) |

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env   # fill in keys; never commit .env
```

| Variable | Purpose |
|---|---|
| `SERP_PROVIDER` | optional; forces one provider (`serphouse`, `dataforseo`, `brightdata`, `fake`) for every command. Leave unset to use the per-command defaults |
| `SERPHOUSE_API_KEY` | SERPHouse API key |
| `BRIGHTDATA_API_KEY`, `BRIGHTDATA_ZONE` | Bright Data API key and SERP API zone name (the default for `check` and `probe`) |
| `DATAFORSEO_LOGIN`, `DATAFORSEO_PASSWORD` | DataForSEO API login and password (from the DataForSEO dashboard); `check`'s fallback |
| `OPENROUTER_KEY` | OpenRouter key, the default LLM for drafting (`OPENROUTER_API_KEY` also works) |
| `OPENROUTER_MODELS` | optional; comma-separated `:free` models tried in order (overrides `config/settings.yaml`) |
| `GEMINI_API_KEY` | only if you turn Gemini on in `llm.chain` (off by default) |
| `GEMINI_MODEL` | optional; overrides `gemini_model` in `config/settings.yaml` (default `gemini-3.8-flash`) |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | path to the service account file, or the JSON itself |
| `SHEET_ID` | the **test** sheet (share it with the service account email as Editor) |
| `TRACKER_REDACT_LOGS` | optional; `1` names queries by a short hash in log lines instead of the prompt (set by the GitHub Actions workflow) |

Inputs:
- The blog list for matching (title, URL, SEO title) is fetched at the start of every run from the
  public WordPress REST API (`blog_source.wordpress_api` in settings.yaml; read-only GETs, no login).
  `blogs.csv` is the fallback when that fetch fails, and keeps the primary keyword and editorial
  cluster of the blogs it lists; a new post gets its cluster from its WordPress category (the cluster
  `labels` in programs.yaml), else from match_terms. Blogs in the file that are no longer on WordPress
  are kept, so past citations still match.
- `blogs.csv` has the columns `title, primary_keyword, url`, and optionally `cluster` and `seo_title`
  - `cluster` is the editorial cluster (FDE, GenAI, AI Operations, Quantum Computing, AI Marketing,
    AI Product Mgmt). It names a cluster in `config/programs.yaml` by key, name or label. Only a
    blog with an empty `cluster` is assigned by keyword (`match_terms`).
- `gsc.csv` has `query, impressions`; a raw GSC "Queries" export also works

Samples are in `data/sample/`. Keep real exports in `data/private/`, which is gitignored.

### SERP providers and devices
The adapters fetch google.com, India, English, for the configured device, and return the same statuses.
- **brightdata** (default for `check` and `probe`, desktop only): `POST api.brightdata.com/request`
  with the `BRIGHTDATA_ZONE` zone and `brd_ai_overview=2`. Sources come from
  `ai_overview.references[]`; bare-domain hrefs are matched like hidden links. A request or render
  failure ("502 expect_element") is retried twice, after 10 s and then 30 s.
- **Retry pass:** a `check` that still fails after both retries is held back, not written. At the
  end of the run every failed prompt is re-checked once on Bright Data, up to 2 requests each
  (`recheck_attempts`; 0 turns it off), and the run log says how many recovered. Recovered checks
  and the rest are written after the run's other checks; a run cut short still writes them, as failed.
- **Fallback:** a `check` that still fails after the retry pass runs once on DataForSEO (`serp_fallback`
  in `settings.yaml`). The Checks `provider` column (X) says which provider answered, and the run
  log counts the fallbacks. At most 10 fallback calls run per check (`max_fallback_calls`).
  `--max-cost` caps the DataForSEO spend only and can lower that, and the fallback is off (with a
  warning) without DataForSEO credentials.
- **Bright Data credit guard:** before a `check` on Bright Data, the credits needed are estimated as
  checks × 2. This month's Bright Data credits come from the Costs tab (`serp calls` on
  `brightdata` rows, plus `runs/cost_log.csv` for local dry runs). If the run would take the month
  past 4,500 (`brightdata_credits` in `settings.yaml`), `check` exits with code 6 before any call,
  with no DataForSEO fallback. Otherwise the run's calls are capped at the credits left.
- **dataforseo** (fallback for `check`): `POST /v3/serp/google/organic/live/advanced`
  with `location_code` 2356 and `load_async_ai_overview: true`, which returns complete AI Overviews.
  About $0.004 per call; `check` logs the estimated cost (checks × rate) before it starts.
  A task that fails with a transient status (40101 "Internal SE Server Error", or a 5xxxx
  internal error) is retried once after 5s; the retry is a billed call.
- **serphouse** (default for `select` probes): `POST /serp/live`. For most commercial queries it
  returns the AI Overview without its sources (`incomplete`): 15 of 15 in one `select` run. That is
  enough for a probe, which only asks whether an AI Overview is shown.

The per-command defaults are `serp_provider` in `config/settings.yaml`. `--provider` (before or
after the command name) overrides them, then `SERP_PROVIDER`. The provider and device in use are
logged at the start of every run.

Devices come from `devices` in `config/settings.yaml` (default `[desktop]`; set `[mobile, desktop]`
to check both). `--device desktop|mobile` overrides it for one run and can be repeated. `check` runs
every prompt once per device; `select` probes and `probe` use the first device. Mobile citations
are only partly matched for now (see "Mobile references" in `docs/decisions.md`).

### Prompt sets
Prompts live in the Sheet's Prompts tab, each in a prompt set (`prompt set` column):
- **core**: the headline set. The original 38 FDE/GenAI prompts (frozen) plus curated files added
  with `curate <file>`.

`curate` probes every new prompt once on Bright Data. An AI Overview makes it `active`; none makes
it `inactive` with reason `no_aio`. Inactive prompts are kept, and `reprobe` (monthly) probes them
again 4+ weeks after their last probe, along with any candidate whose probe failed. Both respect
the Bright Data credit guard and save every outcome even if the run is cut short.
- **discovery**: `select`'s LLM drafts (OpenRouter, then Gemini) for the active, non-frozen
  clusters. It holds at most 50 probed prompts and is replaced each month; the old pool stays in the
  tab as `rotated`. Its checks are tagged `discovery` in Checks and kept out of the headline
  numbers (dashboard and Summary tab). Prompts already in the tab aren't drafted again. `check`
  runs `check_sets` (core, topic_pool, listicles) by default; the Monday GitHub Actions run adds discovery
  (`--sets core,topic_pool,listicles,discovery`), so it is checked weekly.
  `--cluster fde` (or the `cluster` input of a manual `check` workflow run) checks one cluster: its
  core prompts and its blogs' topic-pool prompts, with the same credit guard and LookerData rebuild.
- **listicles**: one buyer search per Acme listicle whose primary keyword isn't tracked yet,
  loaded with `curate data/private/listicle_prompts.csv --set listicles` (prompt, cluster,
  blog_url, slug, primary_keyword). The prompt is used as written; `source inputs` tags it with the
  blog slug, blog URL and primary keyword. A prompt that is a near-duplicate of one already in the
  Prompts tab (token sort ratio ≥ 90) is skipped and logged; `--keep "<prompt>"` adds one anyway when
  it is a different search despite the wording. It is probed like the core and checked in
  every scheduled run; LookerData's `set group` is `listicles`. `curate` logs the credit cost of the
  probes and of checking the new prompts each run before it adds anything.
- **topic_pool**: one GSC query per blog, prompt type `topic`. It is loaded with
  `curate data/private/blog_topic_pool.csv --set topic_pool` and probed like the core. Monthly,
  `refresh-topics` re-derives the topics of the blogs already in it (a topic prompt that isn't
  retired) from GSC: the Search Console API when `GSC_SITE_URL` is set, else an
  export by query and page (`--gsc`). Per blog it takes the top query by impressions with average
  position ≤ 15 and ≥ 10 impressions. It leaves out branded queries, queries with a search operator
  (`after:`, `before:`, `site:`, `-site:`, `inurl:`, `intitle:`) or quotes, queries over 12 words,
  and anything already in the Prompts tab, then probes the new ones. A topic prompt with no AI Overview and no citation in 2
  months is `retired`. New blogs come in only through `refresh-topic-pool` (monthly, before `refresh-topics`): for
  each blog with no topic_pool prompt yet (any status, so a retired topic isn't re-added) it takes the
  best query of the last 28 days from the Search Console API, by the same rules, leaving out
  near-duplicates of a core prompt (token sort ratio ≥ 90). It adds at most `topic_pool_new_per_run`
  (20; the rest carry over to next month) with today's date in `added`, logs the Bright Data credit cost before adding anything, and
  probes them. Until the service account can read the property (no `GSC_SITE_URL`, or HTTP 403) it
  skips with a message and exits 0.

```bash
.venv/bin/python -m tracker curate data/private/core_prompts_v2_new112.csv            # core
.venv/bin/python -m tracker curate data/private/blog_topic_pool.csv --set topic_pool
.venv/bin/python -m tracker curate data/private/listicle_prompts.csv --set listicles --dry-run  # the credit cost
.venv/bin/python -m tracker refresh-topic-pool --dry-run   # new blogs' 28-day top query, and the credit cost
```

### Funnel stage
Every prompt gets a funnel stage from `tracker/funnel.py`: deterministic rules (no LLM), checked in
order, first match wins. **BOFU** is choosing or paying for a programme ("metro tech fde course fees"),
**MOFU** is weighing a career path ("fde salary in india"), and **TOFU** is learning a topic ("what is
rag"). The Prompts tab stores the stage in `funnel` and the rule that decided it in `funnel rule`.
Both are worked out again every time the tab is written, so a new prompt is classified as it is
added. To correct one, type BOFU, MOFU or TOFU into `funnel override`: it wins over the rules, and
`funnel rule` then reads `override`. LookerData carries the stage in `funnel`. `classify-funnel`
fills every row now and prints the counts per stage. It labels only: it adds, changes or probes no
prompt and leaves Checks alone.

```bash
.venv/bin/python -m tracker classify-funnel --dry-run   # counts per stage, nothing written
.venv/bin/python -m tracker classify-funnel             # fill funnel / funnel rule, rebuild LookerData
```

The rules are regression-tested against `tests/fixtures/funnel/`: 239 hand-labelled prompts (stage and
rule) and 25 prompts the rules were not written from (stage). Both must pass at 100%, so a rule change
that moves any of them fails the tests.

### Brand
Every prompt also gets a brand: **own** (AcmePro, AcmeHub, Acme), **partner** (Metro Tech, IIM
Trichy), **competitor** (other course providers and institutes, and every other named IIT or IIM), or
**non-branded**. The name lists live in `config/brands.yaml`. Groups are checked in that order and the
first one named in the prompt wins, so "acmepro vs fde hub" is own. Names match whole words, case
aside, and their words may be joined by a space, dot, hyphen or nothing, so `fde hub` also matches
`fde.hub`. A bare "iit" names no institute and stays non-branded. The Prompts tab stores the result
in `brand`, worked out on every write like `funnel`. A brand typed into `brand override` wins.
LookerData carries it in `brand`. `classify-brand` fills every row and prints the counts. Like
`classify-funnel`, it only labels.

```bash
.venv/bin/python -m tracker classify-brand --dry-run    # counts per brand, nothing written
```

### Candidate sources
- **gsc**: queries from `--gsc` that match an active cluster's `match_terms` and contain a BOFU
  term (best, top, course(s), fee(s), cost, price, vs, versus, worth, certification, certificate,
  salary, training, program(me), institute, online, review(s), compare, which, near me).
  - Own-brand queries (`brand_terms` in `config/programs.yaml`: AcmePro, AcmeHub, Acme)
    are kept only as comparisons. If one also names a competitor or has a comparison word (vs,
    versus, compare, better than, alternatives, difference between), it's tagged
    `brand_comparison`, e.g. "acmepro vs fde hub". Navigational or pure-brand queries
    ("acmepro login", "acmepro fde course reviews", "acmehub acme") are dropped.
  - Competitor-brand queries (`competitors`) are kept and tagged `competitor`.
  - Ranked by impressions; near-duplicates are dropped. Searches that differ only in synonyms,
    plurals or word order form one intent group (gen ai/genai/generative ai, best/top,
    course/courses and fees/fee/cost/price are treated as the same), and at most
    `max_per_intent_group` (2) per group are kept. The same rule applies in select's dedupe
    across all sources, before any probe.
- **llm**: an LLM drafts BOFU searches per blog, mainly to find searches we don't appear for in GSC.
  Models are tried in order from `llm.chain` in `config/settings.yaml`:
  - The default chain is OpenRouter free models only. Gemini is available but off.
  - Each call has a 60s timeout and up to 2 retries on 429/5xx/529, then moves to the next model.
    A model that fails is skipped for the rest of the run.
  - If every model fails, `select` logs a warning and carries on with GSC candidates only.
- **both** (default): GSC candidates go first, so a search found by both sources keeps its GSC
  version and is noted "also from llm".
- **none**: only the `--prompts` file.

`--prompts <csv>` adds candidates from a file, with no drafting. It needs the columns `prompt` and
`cluster`; `source` and `intent` are optional, and `source` defaults to `manual`. It works for a
saved `candidates.csv` or a hand-made list. These candidates still go through dedupe, the probe
filter and scoring, and the flag combines with any `--source`.

With `--no-probe`, the file is treated as a curated list: every prompt is kept as-is (reason
"curated, not probed"), even without a GSC match. They still go through dedupe and intent
grouping, and they take their `keep_top` slots first.

Each probe logs `probe 12/37: <prompt>`. SERPHouse requests time out after 30s per attempt (up to
3 attempts) and every failed attempt is logged, so a bad network can't hang `select` silently.

Drafted LLM candidates are written to `runs/<run>/candidates.csv` per blog as they are drafted,
before any probe SERP call. If a run stops, re-use them without drafting again:
`select --source gsc --prompts runs/<run>/candidates.csv ...` gives the same result as `both`.

## Run

```bash
# 1. pick prompts (spends SERP calls only on probes for candidates with no GSC match)
.venv/bin/python -m tracker select --blogs data/private/blogs.csv --gsc data/private/gsc.csv --dry-run

#    GSC only: no LLM, no key needed. Add --no-probe to make no SERP calls either.
.venv/bin/python -m tracker select --source gsc --gsc data/private/gsc.csv --dry-run

#    quick LLM test on the first 3 blogs in active clusters
.venv/bin/python -m tracker select --source llm --limit 3 --no-probe \
    --blogs data/private/blogs.csv --gsc data/private/gsc.csv --dry-run

#    draft for clusters that aren't active yet: writes runs/draft-*/, never the active set or Sheet
.venv/bin/python -m tracker select --clusters aiops --keep-top 20 --max-serp-calls 40 \
    --blogs data/private/blogs.csv --gsc data/private/gsc.csv

# 2. check them (twice a day); --save-raw keeps the JSON for fixtures
.venv/bin/python -m tracker check --dry-run --save-raw

# spot-check one query against what you see on Google
.venv/bin/python -m tracker probe "best generative ai course in india" --save /tmp/raw.json

# check both devices this run, or probe through SERPHouse instead of DataForSEO
.venv/bin/python -m tracker check --dry-run --device desktop --device mobile
.venv/bin/python -m tracker probe --provider serphouse "forward deployed engineer salary in india"

# rewrite the LookerData tab now (check does it after every run) and compare it with the Looker tab
.venv/bin/python -m tracker rebuild-looker

# end-to-end test on a small prompt file; runs/active_prompts.json is left untouched
.venv/bin/python -m tracker check --prompts data/private/test_prompts.csv --dry-run --max-cost 0.05
```

Without `--dry-run`, output goes to the Google Sheet, which keeps the history of real runs: `select`
replaces the Prompts tab, and `check` runs the prompts it marks active and appends to Checks (see
[Output](#output)). With `--dry-run`, `check` runs `runs/active_prompts.json` and CSVs are written
to `runs/dry-run-*/`. `migrate` imports the existing `runs/` history into the Sheet once (see
[SETUP.md](SETUP.md)).
`--max-serp-calls` caps SERP calls per run (default in `config/settings.yaml`; retries count).
`check --max-cost <usd>` exits with code 3 before any SERP call if the estimate is over the limit.
Otherwise it becomes a hard cap that includes retries: $0.40 at $0.004 per call allows 100 calls,
so 50 checks leave room for 50 retries. If retries use up the cap, the remaining checks are
skipped with a warning. The cost log's estimate counts every call made, retries included.

## Dashboard

```bash
.venv/bin/python -m tracker report            # dashboard/index.html from the Sheet
.venv/bin/python -m tracker report --dry-run  # the same from runs/ (local CSVs)
.venv/bin/python -m tracker report --sample   # dashboard/sample.html, fake data for screenshots
```

`report` reads the Sheet's Prompts, Checks and Costs tabs, and `data/private/blogs.csv` (to map
gaps to a blog; the Sheet's Blogs tab when the file isn't there). Without Sheet credentials, or with
`--dry-run` / `--runs DIR`, it reads `runs/active_prompts.json`, the latest `prompts.csv`, every
`checks.csv` under `runs/` and `runs/cost_log.csv` instead. History is
**per prompt**: every number except spend and the trend uses the checks of prompts that are active
now, from every real run, so adding or removing prompts never discards the history of the prompts
that stay. Each check row records the set it ran on (`prompt set`). Test runs (`check --prompts`,
tagged `file:<name>`) never count; untagged older runs count only if they checked a set some
`select` produced. What's left out is listed in a small "other runs" note. It writes **one self-contained HTML file**:
the data is embedded, the charts are plain SVG, and it makes no network calls. Open it in a
browser, and re-run `report` after each `check` to refresh it. Light and dark mode follow the
OS, with a toggle.

**Match methods.** Every one of our pages records how it was recognised, so each citation can be
audited (Checks `match method`, and the tag in `our pages`):

| Method | When | Counts as |
|---|---|---|
| `exact_url` | the reference URL is the page (a /acme/blog/ URL, or another acmehub.example / acmepro.example URL) | acme cited (blog URL) or brand cited |
| `exact_title` | a hidden link labelled AcmeHub whose normalised title equals the title or SEO title of exactly one blog | acme cited |
| `exact_title_prefix` | the same for a title Google truncated: with the trailing "..." / "…" cut, at least 6 words that begin the title or SEO title of exactly one blog | acme cited |
| `fuzzy_title` | a hidden AcmeHub link whose title is close to a blog's (token_set_ratio 85+), or equals or begins two blogs' titles | **acme probable** only: an AcmeHub page, never the blog |
| `domain_only` | a hidden link with only the site label (AcmeHub or AcmePro) | brand cited, `cited url` left empty |
| `none` | the AI Overview cites none of our pages | nothing |

Every `ok` check writes a match method (V). Checks without sources (`no_aio`, `incomplete`,
`failed`) leave it blank. Whenever V names one of our pages, W holds the title the AI Overview
showed for it, so a title-based citation can always be checked against the blog later. W is empty
only for an `exact_url` page that Google showed without a title; the URL in H is the evidence there.

Hidden links are `google.com/goto` links whose real URL is encrypted (both devices, DataForSEO)
and bare-domain hrefs such as `https://www.acmehub.example` (Bright Data); only the site label and
title are readable. Title normalisation: lowercase, punctuation and whitespace collapsed, and a
trailing site suffix (" - AcmeHub", " | AcmePro", " - Acme Blog") dropped. A truncated title
("...") is verified only by a unique prefix of 6 or more words (`exact_title_prefix`); a shorter or
shared one is at best `fuzzy_title`. Titles are compared with the post title and the
**SEO title** (`seo_title` in `blogs.csv`, the page's `<title>` from Yoast), which Google usually
shows. Fill or refresh it with the read-only command below; it reads each blog page's head and
never writes to WordPress (the REST API isn't exposed on /acme).

```bash
.venv/bin/python -m tracker seo-titles             # fills seo_title for every /acme/blog/ row
.venv/bin/python -m tracker seo-titles --refresh   # re-fetch titles already set
```

Checks written before match methods tagged pages `[title]` (a similarity match at the time) and
`[label]`; they read as `fuzzy_title` and `domain_only`. Their `acme cited` stays as recorded.

```bash
.venv/bin/python -m tracker rematch --dry-run   # what re-matching the Sheet's checks would change
.venv/bin/python -m tracker rematch             # no SERP calls
```

`rematch` handles the Sheet's Checks rows in three ways:
- **A saved raw response exists** (`runs/raw-*`, from `check --save-raw`): the row is matched again,
  and G–W are rebuilt exactly as a live check writes them. N–P (status, error, prompt set) are
  kept.
- **No saved response, and the only citation was a `[title]` similarity match:** the AI Overview
  title was never recorded, so the citation can't be verified. G becomes "no", H, I and T are
  cleared, and U (acme probable) is "yes". A row we can't verify doesn't count as cited.
- **Any other row:** it keeps what it recorded. Only U–W are filled in, from its tags.

Columns A–F are never written. New columns only ever go after the existing ones, because
the Looker Studio dashboard reads Checks by column letter.
`probe` prints each of our pages with its method and the AI Overview title.

Sections:
1. **Headline numbers:** prompts tracked, checks run, AI Overview presence %, **Acme blog
   cited** % (a /acme/blog/ page), **Acme / AcmeHub cited — any page** % (the blog
   or any other acmehub.example page, split into blog and other AcmeHub; AcmePro is not
   included, it has its own section), incomplete rate %, last check,
   and DataForSEO cost so far. Cost covers every run: the
   billed amount where a run logged it, otherwise the run's estimate.
   **Wins scoreboard**, right below, headed "Cited for X of N tracked prompts": every active
   prompt the Acme blog or another AcmeHub page was cited for in any run, with the page, best position, cited in X of
   Y runs (a run counts when it got an answer: ok or no AI Overview), last cited, and a "lost in
   latest run" tag. Most consistent first, then best position. **AcmePro.example (sister brand)**
   follows with the same columns for AcmePro pages; a blog + AcmePro double citation shows in both.
   Old checks that only recorded "a brand page was cited" count on neither board.
2. **By cluster:** AI Overview presence and both citation rates per cluster.
3. **Gaps (the action list):** an AI Overview with sources that doesn't cite Acme, using the
   latest check per prompt and device. Sorted by buying intent, then GSC impressions. Each row
   shows who is cited instead, our organic rank, and the Acme blog to improve (the blog the
   prompt was drafted from, or the closest title/keyword match in the cluster). Organic rank is
   the best Acme result in the top 10, or "not in top 10". On desktop it's a domain-level
   match (any acmehub.example result), because the organic links are opaque Google redirects.
4. **By blog:** each Acme page cited, the prompts citing it and its best position; then the
   blogs tracked prompts map to that were never cited.
5. **Top competing domains:** the share of the latest AI Overviews that cite each domain.
6. **All prompts:** sortable, filterable by cluster, device and status. Shows blog cited, any page
   cited, the cited URL and its page type: blog, program page (URL path has course, program or
   academy) or other page, with the site (AcmeHub or AcmePro), and cited in X of Y runs.
7. **Trend:** blog citation rate per check run (one point per run timestamp), over the prompts that
   run checked. It shows "needs 2+
   check runs" until there are two.

`dashboard/` is gitignored, because the real dashboard embeds GSC queries and results. Only
the generator (`tracker/report/`) is committed. The `--sample` data is invented: its competitor
domains use the reserved `.example` TLD.

Every `check`, `probe` and `select` run appends a row to `runs/cost_log.csv` (provider, devices,
checks, SERP calls, estimated and billed USD), and to the Sheet's Costs tab for real runs (and for
`probe` when the Sheet is configured). DataForSEO reports what it billed for each call.

### Live dashboard (Vercel)

`web/` deploys to Vercel: the page reads the LookerData tab through `/api/data` (cached for 5
minutes) behind a basic-auth password. Setup and environment variables: SETUP.md. A funnel filter
under the tabs (All · BOFU · MOFU · TOFU) applies to every tab. "By funnel stage", next to "By
programme", shows the citation rate and prompts cited per stage. Each prompt carries its stage as a
small label in the prompt tables and the prompt detail panel. A brand filter sits next to it: All ·
Branded · Non-branded, where branded is own + partner + competitor. Each button shows its prompt count,
e.g. "Branded (20)". "Branded vs non-branded" shows the citation rate and "x of y prompts cited" for the
two groups. "Show breakdown" expands it to own / partner / competitor / non-branded. The data keeps
the four-way `brand`.

## Scheduled checks on GitHub Actions

`.github/workflows/check.yml` runs `check` (Bright Data, DataForSEO fallback, desktop, `--max-cost 0.40`) on the Sheet's
active set every Monday and Thursday at about 06:30 IST, and on demand (**Actions → check → Run
workflow**), then builds the dashboard from the Sheet. The offline tests run first, so a broken
build fails before any paid call. A run fails visibly when a step fails, including `check` exit
code 5 (every check failed) and 6 (the Bright Data credit guard). Prompt text is hashed in log lines and no SERP response is printed.
The dashboard is uploaded as a 30-day artifact only when the repository is private, because it
holds company data. One-time setup (the Sheet, sharing, secrets, migration): [SETUP.md](SETUP.md).

## Scheduled daily run (local)

`scripts/daily_run.sh` runs `select --source both` (SERPHouse probes) and then, only if at least
10 prompts are active, `check` on the default provider (Bright Data, with the DataForSEO fallback),
as dry runs. It needs `BRIGHTDATA_API_KEY` and `BRIGHTDATA_ZONE` in `.env`.
- **Logs:** `runs/logs/<date>.log`.
- **Stops:** on the first error, with a non-zero exit code.
- **Cost cap:** `--max-cost 0.40` caps the DataForSEO fallback calls.
- **Exit codes:** 0 ok, 3 over the cost cap, 4 fewer than 10 active prompts, 6 over this month's
  Bright Data credits, anything else a failed step.

`select`'s provider is passed explicitly; `check` uses the per-command default, so a
`SERP_PROVIDER` line in `.env` would override it (with a warning).

It is scheduled with a LaunchAgent that is not in the repo:
`~/Library/LaunchAgents/com.prakhar.citationtracker.plist`. It runs the script at 05:45 local
time, after the OpenRouter free quota resets at 05:30 IST, and writes stdout/stderr to
`runs/logs/launchd.log`. It is **one-shot**: the plist sets `CITATION_TRACKER_ONE_SHOT=1`, and the
script then disables and unloads the agent when it finishes, so it doesn't repeat (even after a
reboot) until it is loaded again.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>com.prakhar.citationtracker</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>/Users/prakharjaiswal/Citation_Tracker/scripts/daily_run.sh</string>
    </array>
    <key>WorkingDirectory</key><string>/Users/prakharjaiswal/Citation_Tracker</string>
    <key>StartCalendarInterval</key>
    <dict><key>Hour</key><integer>5</integer><key>Minute</key><integer>45</integer></dict>
    <key>EnvironmentVariables</key>
    <dict><key>CITATION_TRACKER_ONE_SHOT</key><string>1</string></dict>
    <key>StandardOutPath</key><string>/Users/prakharjaiswal/Citation_Tracker/runs/logs/launchd.log</string>
    <key>StandardErrorPath</key><string>/Users/prakharjaiswal/Citation_Tracker/runs/logs/launchd.log</string>
    <key>RunAtLoad</key><false/>
</dict>
</plist>
```

```bash
mkdir -p runs/logs                      # launchd won't create the log folder
# load (also re-arms it after a one-shot run, which disables it)
launchctl enable gui/$(id -u)/com.prakhar.citationtracker
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.prakhar.citationtracker.plist
# check it's loaded
launchctl list | grep citationtracker   # "-  0  com.prakhar.citationtracker" = loaded, not running
# unload
launchctl bootout gui/$(id -u)/com.prakhar.citationtracker
```

For the run to happen:
- You must be **logged in**. A LaunchAgent runs in your user session.
- The Mac must **not be shut down**.
- If it is **asleep** at 05:45, launchd runs the job when the Mac next wakes, not at 05:45.
- Keep it **plugged in**: a laptop on battery with the lid closed may not wake for long.

To wake it just before the run (one-off, for tomorrow):

```bash
sudo pmset schedule wake "11/10/2026 05:40:00"
pmset -g sched                          # confirm; cancel with: sudo pmset schedule cancelall
```

## Output

The Google Sheet is the store for real runs; `--dry-run` writes the same tables as CSVs under
`runs/dry-run-*/`. Values are written raw, so dates, times and prompts come back unchanged.

| Tab | Columns |
|---|---|
| Prompts | prompt, cluster, source (gsc/llm), brand tag (competitor / brand_comparison), intent, score, status (active/dropped), reason, source inputs, prompt set, added, last probed, prompt type, funnel (BOFU/MOFU/TOFU), funnel rule (the rule id, or `override`), funnel override (typed by hand; wins over the rules), brand (own / partner / competitor / non-branded, from `config/brands.yaml`), brand override (typed by hand; wins) |
| Checks (A–X; the Looker Studio dashboard reads columns by letter, so new ones only ever go after X) | date, time, prompt, cluster, device, ai overview shown, acme cited, cited url, position, brand cited, organic rank, rank match (`url` = exact Acme URL, `domain` = only acmehub.example was visible), competing domains, check status, error, prompt set, brand url, brand position (first other acmehub.example / acmepro.example page cited), our pages (every Acme / AcmeHub / AcmePro page cited with its match method, untagged = `exact_url`: `#2 url \| #4 [exact_title] url \| #5 [fuzzy_title] url \| #6 [domain_only] AcmePro page (URL hidden)`), acme match (`url`, or `title` when the cited blog was an exact title match), acme probable (a `fuzzy_title` blog match and no exact one), match method and aio source title (the method and raw AI Overview title of the page the check is judged on: the cited blog, else the probable one, else the first other brand page), provider (X: `brightdata`, or `dataforseo` when the check fell back) |
| Costs | one row per paid run: date, time, command, provider, devices, checks, serp calls, estimated usd, billed usd |
| Blogs | title, primary_keyword, url, seo_title, cluster (from `migrate`); the fallback when the WordPress fetch fails and `data/private/blogs.csv` isn't there, e.g. on GitHub Actions |
| LookerData | rebuilt as plain values (no formulas) at the end of every `check`, or by `rebuild-looker`: one row per Checks row. A–X reproduce the hand-built `Looker` tab's formulas (run, date, prompt, prompt key, active prompt, cluster, device, answered, aio with sources, blog cited, acme or hub cited, acmepro cited, our cited page, our position, competitors cited, check status, probable blog, match method, aio source title, provider, set group, prompt type, original 38, cited date), then Y blog slug, Z cited title, AA cited flag (`cited` / `probable` / `brand only` (an AcmeHub/Acme page, no verified blog) / `acmepro only` / `not cited` / `no AIO` / `check failed` (failed or incomplete); probable rows have no slug; AB our pages count (distinct Acme/AcmeHub pages cited, a hidden-URL one included) and AC all our pages (their URLs, comma-separated, best position first; our cited page stays the Looker tab's); AD prompt top page url, AE prompt top page slug and AF prompt pages cited (`slug (×n) · slug (×n)`), the same on every row of a prompt key: counted from our cited page, most cited first, ties to the most recently cited; AG funnel (the prompt's stage, override included); AH brand (override included). The `Looker` tab itself is only read, to compare totals |
| Summary | per cluster and device, ALL per device, and ALL / ALL when more than one device ran: checks, ok, incomplete, no_aio, failed, AI Overview presence %, Acme citation rate %, incomplete rate %, brand citation rate % (other AcmeHub and AcmePro pages), any page citation rate % (Acme blog or another AcmeHub page) |

Sample `Checks` rows, built from the real DataForSEO and SERPHouse fixtures:

```
date,time,prompt,cluster,device,ai overview shown,acme cited,cited url,position,brand cited,organic rank,rank match,competing domains,check status,error
2026-11-09,17:12,forward deployed engineer salary in india,fde,desktop,yes,no,,,no,,,"linkedin.com, fde.hub, ambitionbox.com, buildfastwithai.com, secondtalent.com, nareshit.com",ok,
2026-11-09,17:08,forward deployed engineer salary in india,fde,mobile,yes,no,,,no,,,"arivuskills.com, glassdoor.co.in",ok,
2026-11-06,17:08,forward deployed engineer salary in india,fde,mobile,yes,,,,,,,,incomplete,AI Overview sources did not load
2026-11-05,18:19,best forward deployed engineer course in india,fde,mobile,no,,,,,,,,no_aio,
```

The first two rows are DataForSEO and the last two SERPHouse. SERPHouse missed the sources for
the same query. The mobile DataForSEO row lists only 2 competing domains because 4 of its 6
references are opaque `google.com/goto` links.

## Tests

```bash
.venv/bin/pytest
```

All tests run offline, using fake providers and fake HTTP sessions. The SERPHouse tests use real
captured responses in `tests/fixtures/serphouse/`. The DataForSEO tests use real
captures in `tests/fixtures/dataforseo/` (see the README in that folder).

## Layout

```
tracker/checks/   SERP adapter interface, Bright Data, SERPHouse and DataForSEO adapters, fake provider, call budget
tracker/match/    URL normalisation, Acme / brand / competitor matching
tracker/prompts/  Gemini drafting, filtering, scoring, dedupe
tracker/funnel.py funnel stage rules (BOFU / MOFU / TOFU)
tracker/brand.py  brand of a prompt from config/brands.yaml
tracker/output/   row building, summary, Sheets and CSV writers
tracker/config/   YAML + CSV loaders
tracker/report/   dashboard data builder, HTML template, sample data
web/              live dashboard on Vercel: page, /api/data from LookerData, basic auth (SETUP.md)
config/           programs.yaml (clusters), settings.yaml, brands.yaml (own / partner / competitor names)
.github/workflows/ check.yml: scheduled checks on GitHub Actions (setup in SETUP.md)
docs/decisions.md key choices and why
```
