"""Re-match saved checks with the current matcher (auditable match methods), offline.

Three kinds of row:
- full: a saved raw response (runs/raw-<stamp>/<device>-NNN.json, from `check --save-raw`). It is
  parsed and matched again, and G-W are rebuilt exactly as a live check writes them (`check_row`),
  keeping the row's own N check status, O error and P prompt set.
- unverified: no saved response, and its only Acme citation was a similarity ([title]) match. The
  AI Overview title wasn't recorded, so it can't be checked: G acme cited = no, H cited url, I
  position and T acme match are cleared, and U acme probable = yes. A row we can't verify must
  not count as cited.
- fill: every other row keeps what it recorded; U-W are filled in from it (`our pages` tags:
  untagged = exact_url, [title] = fuzzy_title, [label] = domain_only; none of our pages = none).
No SERP call is made. Columns A-F and anything past W are never written.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from tracker.checks import brightdata, dataforseo
from tracker.checks.base import STATUS_OK
from tracker.match import METHOD_FUZZY_TITLE, METHOD_NONE, VERIFIED_METHODS, match_citations
from tracker.output.rows import CHECK_HEADERS, check_row, parse_our_pages
from tracker.site import SITE

FULL, UNVERIFIED, FILL = "full", "unverified", "fill"
REMATCHED = CHECK_HEADERS[6:23]  # G acme cited ... W aio source title
KEPT = ("check status", "error", "prompt set")  # N-P: written back unchanged on full rows
# the Looker Studio dashboard reads Checks by column letter: these must never move
_COL = {h: i for i, h in enumerate(CHECK_HEADERS)}
assert [_COL[h] for h in ("acme cited", "brand cited", "check status", "prompt set", "brand position",
                          "our pages", "acme probable", "match method", "aio source title")] == \
    [6, 9, 13, 15, 17, 18, 20, 21, 22], "Checks columns moved"

Key = Tuple[str, str, str, str]  # date, time, prompt, device


def saved_responses(runs: Path) -> Dict[Key, dict]:
    """(date, time, prompt, device) -> raw body, from every runs/raw-YYYYMMDD-HHMMSS/ folder."""
    out = {}
    for folder in sorted(runs.glob("raw-*")):
        stamp = folder.name[4:]
        date, time = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}", f"{stamp[9:11]}:{stamp[11:13]}"
        for f in sorted(folder.glob("*.json")):
            d = json.loads(f.read_text())
            if isinstance(d, dict) and d.get("body") is not None:
                out[(date, time, d.get("query", ""), d.get("device", f.name.split("-", 1)[0]))] = d["body"]
    return out


def _parse(query: str, body) -> object:
    """DataForSEO bodies carry `tasks`; anything else is a Bright Data parsed SERP."""
    module = dataforseo if isinstance(body, dict) and "tasks" in body else brightdata
    return module.parse_response(query, body)


def _yn(v: bool) -> str:
    return "yes" if v else "no"


def rematched_values(row: Dict[str, str], body, blogs: Sequence) -> Optional[Dict[str, str]]:
    """G-W from the row's saved response, as a live check writes them, or None if the response isn't an
    ok AI Overview."""
    result = _parse(row["prompt"], body)
    if result.status != STATUS_OK:
        return None
    m = match_citations(result, blogs)
    cells = check_row(datetime.now(), row["prompt"], row.get("cluster", ""), result, m, device=row.get("device", ""),
                      prompt_set=row.get("prompt set", ""))
    new = {h: str(v) for h, v in zip(CHECK_HEADERS, cells) if h in REMATCHED}
    new.update({h: row.get(h, "") for h in KEPT})
    return new


def recorded_values(row: Dict[str, str]) -> Dict[str, str]:
    """U-W for a row without a saved response, from what it recorded."""
    if row.get("check status") != STATUS_OK:
        return {"acme probable": "", "match method": "", "aio source title": ""}
    pages = parse_our_pages(row.get("our pages", ""))
    cited = row.get("cited url", "")
    judged = next((p for p in pages if cited and p.url == cited), None) \
        or next((p for p in pages if p.match == METHOD_FUZZY_TITLE), None) or next(iter(pages), None)
    if judged is not None:
        method = judged.match
    else:
        # before `our pages`: a cited or brand URL was always an exact URL match
        method = "exact_url" if cited or row.get("brand url") else ""
    if not method:
        method = METHOD_NONE
    # a [title] tag was a similarity match: probable, whatever `acme cited` recorded at the time
    return {"acme probable": _yn(method == METHOD_FUZZY_TITLE), "match method": method,
            "aio source title": row.get("aio source title", "")}


def unverified(row: Dict[str, str], values: Dict[str, str]) -> bool:
    """Recorded as cited, but only by a similarity match whose AI Overview title wasn't saved."""
    return (row.get("check status") == STATUS_OK and row.get("acme cited") == "yes"
            and values["match method"] == METHOD_FUZZY_TITLE and not row.get("aio source title"))


def classify(row: Dict[str, str]) -> str:
    """verified / probable / domain_only / "" for an ok check, by the Acme / AcmeHub page it's judged on."""
    if row.get("check status") != STATUS_OK:
        return ""
    method = row.get("match method", "")
    if method == METHOD_NONE:
        return ""
    pages = [p for p in parse_our_pages(row.get("our pages", "")) if p.site == SITE.blog_label]
    if not method:
        if row.get("acme cited") == "yes":
            return "verified"  # an old row: only an exact URL could be cited
        if not pages:
            return ""
        method = pages[0].match
    if not pages and row.get("acme cited") != "yes":
        return ""  # judged on a AcmePro page only: not a Acme / AcmeHub win
    if method in VERIFIED_METHODS:
        return "verified"
    return "probable" if method == METHOD_FUZZY_TITLE else "domain_only"


def plan(records: List[Dict[str, str]], responses: Dict[Key, dict], blogs: Sequence):
    """Per row: (sheet row number, new values for the columns it changes, FULL / UNVERIFIED / FILL)."""
    out = []
    for n, row in enumerate(records, start=2):
        key = (row.get("date", ""), row.get("time", ""), row.get("prompt", ""), row.get("device", ""))
        body = responses.get(key)
        new = rematched_values(row, body, blogs) if body is not None and row.get("check status") == STATUS_OK else None
        if new is not None:
            out.append((n, new, FULL))
            continue
        values = recorded_values(row)
        if unverified(row, values):
            values.update({"acme cited": "no", "cited url": "", "position": "", "acme match": ""})
            out.append((n, values, UNVERIFIED))
        else:
            out.append((n, values, FILL))
    return out


def summarise_wins(records: List[Dict[str, str]]) -> Counter:
    return Counter(c for c in map(classify, records) if c)


def ranges(updates) -> List[dict]:
    """Sheet value ranges: G:W for re-matched rows; G:I and T:W for unverified ones; U:W for the rest."""
    data = []
    for n, new, mode in updates:
        if mode == FULL:
            data.append({"range": f"G{n}:W{n}", "values": [[new[h] for h in REMATCHED]]})
        elif mode == UNVERIFIED:
            data.append({"range": f"G{n}:I{n}", "values": [[new[h] for h in ("acme cited", "cited url", "position")]]})
            data.append({"range": f"T{n}:W{n}", "values": [[new[h] for h in CHECK_HEADERS[19:23]]]})
        else:
            data.append({"range": f"U{n}:W{n}", "values": [[new[h] for h in CHECK_HEADERS[20:23]]]})
    return data
