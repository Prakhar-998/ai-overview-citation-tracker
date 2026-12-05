"""Decide whether a SERP result cites Acme, the wider brand, or only competitors."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from rapidfuzz import fuzz

from tracker.checks.base import STATUS_OK, Reference, SerpResult

from tracker.site import SITE

from .urls import domain_of, is_google_redirect, normalise_url, unwrap_google_redirect

ACME_PREFIX = SITE.blog_prefix
ACME_DOMAIN = SITE.blog_domain
RANK_URL, RANK_DOMAIN = "url", "domain"
BRAND_DOMAINS = SITE.domains
# Path words that mark an AcmeHub/AcmePro program (course) page rather than other content
# (topics, articles, events). A heuristic: the cited URL is always shown next to the label.
PROGRAM_PATH_WORDS = ("course", "program", "academy")
PAGE_BLOG, PAGE_PROGRAM, PAGE_OTHER = "blog", "program page", "other page"
# How one of our pages was recognised (the match method, recorded on every page so it can be audited):
#   exact_url    the reference URL is the page (a /acme/blog/ URL, or another acmehub.example/acmepro.example URL)
#   exact_title  a hidden link (google.com/goto, or a bare-domain href) labelled AcmeHub whose title,
#                normalised, equals the title or SEO title of exactly one Acme blog
#   exact_title_prefix  the same for a title Google truncated ("... The Real ..."): with the ellipsis cut,
#                at least 6 words that begin the title or SEO title of exactly one blog
#   fuzzy_title  a hidden AcmeHub link whose title is close to a blog's (or equals two blogs' titles):
#                "acme probable", never "acme cited"
#   domain_only  a hidden link with only the site label ("AcmeHub", "AcmePro") to go on: brand cited
METHOD_EXACT_URL, METHOD_EXACT_TITLE, METHOD_EXACT_PREFIX = "exact_url", "exact_title", "exact_title_prefix"
METHOD_FUZZY_TITLE, METHOD_DOMAIN_ONLY = "fuzzy_title", "domain_only"
METHOD_NONE = "none"  # the AI Overview cites none of our pages: every ok check records a method
METHODS = (METHOD_EXACT_URL, METHOD_EXACT_TITLE, METHOD_EXACT_PREFIX, METHOD_FUZZY_TITLE, METHOD_DOMAIN_ONLY)
VERIFIED_METHODS = (METHOD_EXACT_URL, METHOD_EXACT_TITLE, METHOD_EXACT_PREFIX)  # these count as "acme cited"
PREFIX_MIN_WORDS = 6
_ELLIPSIS = re.compile(r"\s*(?:\.\.\.|…)\s*$")
SITE_LABELS = SITE.labels
# token_set_ratio of a hidden AcmeHub reference title vs a Acme blog title. Google rewrites
# titles: the real fees blog scored 89.5 against its own title; other AcmeHub pages score under 60.
TITLE_MATCH_THRESHOLD = 85
_TITLE_NOISE = re.compile(r"\s*(?:[-|–]\s*" + SITE.label_pattern() + r")?\s*(?:\.\.\.|…)?\s*$", re.I)
# a trailing site suffix: " - AcmeHub", " | AcmePro", " – AcmeHub Acme", " - acmehub.example",
# " - Acme Blog" (73 of the blogs' SEO titles end with it)
_SITE_SUFFIX = re.compile(r"\s*[-|–—:]\s*(?:" + SITE.label_pattern() + r"(?:\s+" + re.escape(SITE.blog_name.lower()) + r")?|"
                          + re.escape(SITE.blog_name.lower()) + r")(?:\s+blog)?\s*$", re.I)


def _on_domain(domain: str, root: str) -> bool:
    return domain == root or domain.endswith("." + root)


def is_acme(url: str) -> bool:
    return (normalise_url(url) + "/").startswith(ACME_PREFIX)


def is_brand(url: str) -> bool:
    """Other acmehub.example / acmepro.example pages. Acme blog pages are not counted here."""
    if is_acme(url):
        return False
    d = domain_of(url)
    return any(_on_domain(d, root) for root in BRAND_DOMAINS)


def page_kind(url: str) -> str:
    """blog (/acme/blog/), program page, or other page, for an AcmeHub/AcmePro URL; "" otherwise."""
    if not url:
        return ""
    if is_acme(url):
        return PAGE_BLOG
    if not is_brand(url):
        return ""
    path = normalise_url(url).split("/", 1)[1] if "/" in normalise_url(url) else ""
    return PAGE_PROGRAM if any(w in path for w in PROGRAM_PATH_WORDS) else PAGE_OTHER


def brand_site(url: str) -> str:
    """AcmeHub (the Acme blog included) or AcmePro, for one of our URLs; "" otherwise."""
    d = domain_of(url) if url else ""
    for label, root in SITE.brand_sites:
        if _on_domain(d, root):
            return label
    return ""


@dataclass
class OurPage:
    """One Acme/AcmeHub/AcmePro page an AI Overview cited."""
    url: str                  # the page URL; the matched blog URL for a title match; "" for a label match
    position: Optional[int]
    site: str                 # AcmeHub (the Acme blog included) or AcmePro
    match: str = METHOD_EXACT_URL
    title: str = ""           # the reference title as the AI Overview showed it

    @property
    def name(self) -> str:
        return self.url or f"{self.site} page (URL hidden)"


def normalise_title(title: str) -> str:
    """For exact title matching: HTML entities decoded, a trailing site suffix (" - AcmeHub") dropped,
    lowercase, punctuation removed, whitespace collapsed."""
    text = _SITE_SUFFIX.sub("", html.unescape(title or "").strip())
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())


def truncated_prefix(title: str) -> str:
    """The normalised words before a trailing "..." / "…" (after any site suffix), or "" if the title isn't
    truncated."""
    text = _SITE_SUFFIX.sub("", html.unescape(title or "").strip())
    if not _ELLIPSIS.search(text):
        return ""
    return normalise_title(_ELLIPSIS.sub("", text))


def _titles(blog) -> List[str]:
    """A blog's post title and its SEO title (the page's <title>), when known."""
    return [t for t in (getattr(blog, "title", ""), getattr(blog, "seo_title", "")) if t]


def match_blog_title(title: str, blogs: Sequence) -> Tuple[Optional[object], str]:
    """The Acme blog (anything with .title, .url and optionally .seo_title) a reference title names, and
    how: METHOD_EXACT_TITLE when the normalised title equals the title or SEO title of exactly one blog;
    METHOD_EXACT_PREFIX when a truncated title ("...") of PREFIX_MIN_WORDS or more words begins the title or
    SEO title of exactly one blog; METHOD_FUZZY_TITLE when either equals or begins several, or the best
    token_set_ratio is TITLE_MATCH_THRESHOLD or more (site suffixes and a trailing ellipsis ignored, titles
    under 3 words never match); (None, "") otherwise."""
    acme = [b for b in blogs if is_acme(getattr(b, "url", ""))]
    ambiguous = False  # equals, or begins, several blogs' titles: a probable match to the closest of them
    exact = normalise_title(title)
    if exact:
        hits = list({normalise_url(b.url): b for b in acme if exact in map(normalise_title, _titles(b))}.values())
        if len(hits) == 1:
            return hits[0], METHOD_EXACT_TITLE
        if hits:
            acme, ambiguous = hits, True
        else:
            prefix = truncated_prefix(title)
            if len(prefix.split()) >= PREFIX_MIN_WORDS:
                hits = list({normalise_url(b.url): b for b in acme
                             if any(normalise_title(t).startswith(prefix) for t in _titles(b))}.values())
                if len(hits) == 1:
                    return hits[0], METHOD_EXACT_PREFIX
                if hits:
                    acme, ambiguous = hits, True
    # the site suffix comes after Google's ellipsis ("... - AcmeHub"), so drop it first, then the ellipsis
    clean = _TITLE_NOISE.sub("", _SITE_SUFFIX.sub("", title or "")).strip().lower()
    if len(clean.split()) < 3 and not ambiguous:
        return None, ""
    best, best_score = None, 0.0
    for b in acme:
        score = max(fuzz.token_set_ratio(clean, t.lower()) for t in _titles(b))
        if score > best_score:
            best, best_score = b, score
    if ambiguous:
        return best or acme[0], METHOD_FUZZY_TITLE
    return (best, METHOD_FUZZY_TITLE) if best_score >= TITLE_MATCH_THRESHOLD else (None, "")


def _our_page(ref: Reference, blogs: Sequence) -> Optional[OurPage]:
    if not ref.url_hidden:
        if is_acme(ref.url) or is_brand(ref.url):
            return OurPage(ref.url, ref.position, brand_site(ref.url), METHOD_EXACT_URL, ref.title)
        if not (is_google_redirect(ref.url) and unwrap_google_redirect(ref.url) is None):
            return None
    site = SITE_LABELS.get((ref.source or "").strip().lower())
    if site is None:
        return None
    # only AcmeHub-labelled links can be a Acme blog; AcmePro titles resembling a blog title
    # (e.g. AcmePro's "AI Engineer Roadmap 2026") would be false blog citations
    blog, method = match_blog_title(ref.title, blogs) if site == SITE.labels.get(SITE.blog_domain) else (None, "")
    if blog is not None:
        return OurPage(blog.url, ref.position, site, method, ref.title)
    return OurPage("", ref.position, site, METHOD_DOMAIN_ONLY, ref.title)


@dataclass
class CitationMatch:
    acme_cited: bool = False     # exact_url or exact_title only
    cited_url: str = ""
    position: Optional[int] = None  # position of first Acme reference in the AIO
    acme_match: str = ""  # "url" or "title" for that reference (the older column; match_method is precise)
    acme_probable: bool = False  # a fuzzy_title match to a blog, and no exact one
    # the method and raw AI Overview title of the page this check is judged on: the Acme page cited,
    # else the probable one, else the first other AcmeHub/AcmePro page
    match_method: str = ""
    aio_source_title: str = ""
    brand_cited: bool = False
    brand_urls: List[str] = field(default_factory=list)
    brand_position: Optional[int] = None  # position of the first other AcmeHub/AcmePro reference
    # every Acme/AcmeHub/AcmePro page cited, in reference order, once each
    our_pages: List[OurPage] = field(default_factory=list)
    organic_rank: Optional[int] = None  # best organic rank of any Acme page
    # "url": a /acme/blog/ URL was seen. "domain": only the acmehub.example domain was visible
    # (opaque Google redirect), so it could be another acmehub.example page. "" when not found.
    rank_match: str = ""
    competing_domains: List[str] = field(default_factory=list)


def match_citations(result: SerpResult, blogs: Sequence = ()) -> CitationMatch:
    """`blogs` (Acme blogs with .title and .url) lets a hidden AcmeHub link count as a blog by title."""
    m = CitationMatch()
    seen = set()
    for ref in result.references:
        page = _our_page(ref, blogs)
        if page is not None:
            # hidden links: one per goto link; bare-domain hrefs repeat, so one per position
            key = normalise_url(page.url) if page.url else (f"{ref.url}#{ref.position}" if ref.url_hidden else ref.url)
            if key not in seen:
                seen.add(key)
                m.our_pages.append(page)
            if page.match == METHOD_FUZZY_TITLE:
                m.acme_probable = True
            elif page.url and is_acme(page.url):
                if not m.acme_cited:
                    m.acme_cited, m.cited_url, m.position = True, page.url, ref.position
                    m.acme_match = "url" if page.match == METHOD_EXACT_URL else "title"
            else:
                if not m.brand_cited:
                    m.brand_cited, m.brand_position = True, ref.position
                if page.url:
                    m.brand_urls.append(page.url)
            continue
        if is_google_redirect(ref.url) and unwrap_google_redirect(ref.url) is None:
            # opaque google.com/goto link from another site: the real domain is unknown, so it is
            # not counted as "google.com"
            continue
        else:
            d = domain_of(ref.url)
            if d and d not in m.competing_domains:
                m.competing_domains.append(d)
    if m.acme_cited:
        m.acme_probable = False
    judged = (next((p for p in m.our_pages if p.url == m.cited_url and p.match in VERIFIED_METHODS),
                   None) if m.acme_cited else None) \
        or next((p for p in m.our_pages if p.match == METHOD_FUZZY_TITLE), None) \
        or next(iter(m.our_pages), None)
    if judged is not None:
        m.match_method, m.aio_source_title = judged.match, judged.title
    elif result.status == STATUS_OK:
        m.match_method = METHOD_NONE
    url_rank, domain_rank = _acme_organic_ranks(result)
    # An exact URL match beats a domain-only match, even a higher-ranked one.
    if url_rank is not None:
        m.organic_rank, m.rank_match = url_rank, RANK_URL
    elif domain_rank is not None:
        m.organic_rank, m.rank_match = domain_rank, RANK_DOMAIN
    return m


def _acme_organic_ranks(result: SerpResult):
    url_rank = domain_rank = None
    for org in result.organic:
        dest = unwrap_google_redirect(org.url)
        if dest is not None:
            if is_acme(dest):
                url_rank = org.position if url_rank is None else min(url_rank, org.position)
        elif org.display_url and _on_domain(domain_of(org.display_url), ACME_DOMAIN):
            domain_rank = org.position if domain_rank is None else min(domain_rank, org.position)
    return url_rank, domain_rank
