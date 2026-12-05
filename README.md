# AI Overview Citation Tracker

[![tests](https://github.com/Prakhar-998/ai-overview-citation-tracker/actions/workflows/tests.yml/badge.svg)](https://github.com/Prakhar-998/ai-overview-citation-tracker/actions/workflows/tests.yml)
![python](https://img.shields.io/badge/python-3.10%2B-blue) ![license](https://img.shields.io/badge/license-MIT-green)

**Does Google's AI Overview cite your pages when people search for what you sell?** Search Console
can't tell you: AI Overview citations don't show up as a separate report. This pipeline measures it
from real Google results, on a schedule, and keeps the history in a Google Sheet and a dashboard.

> This is a sanitised copy of a tracker I built and run in production for an edtech content team.
> Brand names, domains and data are replaced with a fictional company (`Acme`, on `.example`
> domains); everything brand-specific is configuration in [`config/site.yaml`](config/site.yaml).

## The problem

- AI Overviews answer high-intent searches ("best generative ai course in india") above the blue
  links. If they cite a competitor and not you, you lose the click before ranking matters.
- The data has to come from **real SERPs**. Asking an LLM "would Google cite me?" is a guess.
- SERP APIs are paid and flaky: AI Overview sources load asynchronously, providers time out, and
  Google hides many cited URLs behind redirect links that carry only a title.
- Picking *which* searches to track is its own problem: too many burns budget, junk prompts dilute
  the numbers.

## Architecture

```mermaid
flowchart LR
    subgraph Inputs
        GSC[(Search Console<br/>queries)]
        WP[(Blog list<br/>WordPress REST)]
        CFG[/config/*.yaml/]
    end

    subgraph Select["select: prompt layer"]
        CAND[GSC candidates<br/>+ LLM drafts]
        FILTER[filter: real query<br/>or probe shows AIO]
        SCORE[dedupe, intent caps,<br/>score, keep top N]
    end

    subgraph Check["check: SERP layer"]
        PROV{{provider chain<br/>Bright Data → retry pass<br/>→ DataForSEO fallback}}
        PARSE[parse AI Overview<br/>references]
        MATCH[match citations<br/>URL → title → fuzzy → label]
    end

    LLM{{LLM chain<br/>OpenRouter free models<br/>→ Gemini}}
    SHEET[(Google Sheet<br/>Prompts · Checks · Costs)]
    DASH[Dashboard<br/>static HTML / Vercel]
    LOOKER[Looker Studio]

    GSC --> CAND
    WP --> CAND
    CFG --> CAND
    LLM -.drafts.-> CAND
    CAND --> FILTER --> SCORE --> SHEET
    SHEET --> PROV --> PARSE --> MATCH --> SHEET
    SHEET --> DASH
    SHEET --> LOOKER
```

**Prompt layer (`tracker/prompts`)**: candidates come from real Search Console queries and from LLM
drafts per blog post. A candidate survives only if it matches a real query or a single probe shows
an AI Overview for it. Survivors are deduplicated (rapidfuzz), folded into intent groups ("fees /
cost / price"), capped per intent and cluster, scored and trimmed.

**SERP layer (`tracker/checks`)**: one adapter per provider (Bright Data, DataForSEO, SERPHouse, and a
`fake` adapter for tests) behind a common interface. Failed checks go through a retry pass on the
same provider, then a capped fallback to a second provider. Every check ends in one of four
statuses (`ok`, `incomplete`, `no_aio`, `failed`); only `ok` counts in citation rates.

**Citation matching (`tracker/match`)**: Google often cites a page through a redirect link with no
URL, only a title and a site label. Matching runs from strongest to weakest evidence: exact URL →
exact title against the blog list → truncated-title prefix → fuzzy title → label only. Every match
records its method, so the numbers can be audited, and only verified methods count as "cited".

**Cost and safety guards**: a hard cap on SERP calls per run, a `--max-cost` estimate that refuses
to start over budget, a monthly credit guard that stops before a run would overspend, and incremental
writes so an interrupted run keeps its results.

## Stack

| Layer | Tools |
|---|---|
| Language | Python 3.10+, type hints, dataclasses |
| SERP data | Bright Data SERP API, DataForSEO, SERPHouse (adapters with retries and fallback) |
| LLM | OpenRouter (free models, tried in order) with Gemini as fallback, via a provider chain |
| Matching | rapidfuzz, URL normalisation, Google redirect unwrapping |
| Storage | Google Sheets (gspread, service account) as the system of record |
| Reporting | static HTML dashboard, Vercel serverless API (Node), Looker Studio |
| Scheduling | GitHub Actions cron (production), macOS LaunchAgent (local) |
| Quality | pytest: 569 tests, recorded SERP fixtures, golden-file tests for the funnel classifier |

## How to run

```bash
git clone https://github.com/Prakhar-998/ai-overview-citation-tracker.git
cd ai-overview-citation-tracker
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt

# tests: no keys or network needed
.venv/bin/python -m pytest -q

# the dashboard with fake data, no keys needed: opens dashboard/sample.html
.venv/bin/python -m tracker report --sample

# real runs: copy .env.example to .env, add SERP / LLM / Google keys, point config/site.yaml at your domains
cp .env.example .env
.venv/bin/python -m tracker probe "best generative ai course in india"   # one live SERP, parsed
.venv/bin/python -m tracker select --dry-run                              # build the prompt set
.venv/bin/python -m tracker check --dry-run --max-cost 0.40               # check it, CSVs under runs/
```

Without `--dry-run`, results go to the Google Sheet (see [SETUP.md](SETUP.md)). Full command
reference: [docs/operations.md](docs/operations.md). Why things are built the way they are:
[docs/decisions.md](docs/decisions.md).

## Results

- Runs unattended twice a week on GitHub Actions against ~200 tracked searches, with a monthly job
  that re-probes and refreshes the prompt pool.
- Replaced manual spot-checking of AI Overviews with a per-search history: which page is cited, at
  what position, and which competitors are cited instead.
- Citation matching recovers pages Google cites through hidden redirect links (title-only), which a
  URL-only check misses entirely; each match is labelled with how it was made.
- Provider fallback and cost guards keep runs inside a fixed monthly SERP budget.

## Repo layout

```
tracker/
  prompts/   candidate generation (GSC + LLM), filtering, scoring, prompt pools
  checks/    SERP provider adapters (+ fake), retries, fallback
  match/     citation matching and URL normalisation
  llm/       LLM provider chain (OpenRouter, Gemini)
  output/    Sheet rows, Looker data, CSV writers
  report/    dashboard data and HTML template
  site.py    the tracked site, from config/site.yaml
config/      site, settings, programmes/clusters, brand lists
web/         Vercel dashboard (password-protected serverless API over the Sheet)
tests/       pytest suite with recorded SERP fixtures
docs/        operations guide and design decisions
```

## License

[MIT](LICENSE)
