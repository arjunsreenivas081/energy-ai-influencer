"""Stage 1: collect candidate stories from RSS/Atom feeds, filter, dedupe, cluster and rank."""
from __future__ import annotations

import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import List, Optional
from urllib.parse import urlparse

from .config import Config, Feed
from .errors import PermanentError, PipelineError
from .http import Http
from .models import Article, Cluster
from .state import State, url_key
from .textutil import jaccard, norm_text

log = logging.getLogger("energy_reel")

_STOP = set(
    "the a an of to in on for and or with as at by from is are was were be this that its it new says said after over into "
    "how why what who will can may more than up out about".split()
)
_TWO_PART_TLDS = {"co.uk", "com.au", "co.in", "co.jp", "com.br", "co.za"}


def registrable_domain(url_or_host: str) -> str:
    host = urlparse(url_or_host).netloc.lower() if "//" in url_or_host else url_or_host.lower()
    host = host.split(":")[0].removeprefix("www.")
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in _TWO_PART_TLDS:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def _strip_html(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = re.sub(r"&nbsp;|&#160;", " ", s)
    s = s.replace("&amp;", "&").replace("&quot;", '"').replace("&#8217;", "'").replace("&#39;", "'")
    return re.sub(r"\s+", " ", s).strip()


def _parse_date(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_feed(xml_bytes: bytes, feed: Feed) -> List[Article]:
    """Parse RSS 2.0 or Atom into Articles. Tolerant: skips malformed items."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise PipelineError(f"{feed.name}: feed is not valid XML ({e})") from e
    out: List[Article] = []
    for node in root.iter():
        if _local(node.tag) not in ("item", "entry"):
            continue
        f = {}
        link = ""
        for ch in node:
            t = _local(ch.tag)
            if t == "link":
                link = link or (ch.get("href") or (ch.text or "")).strip()
            elif t in ("title", "description", "summary", "pubDate", "published", "updated", "encoded", "content"):
                f.setdefault(t, (ch.text or "").strip())
        title = _strip_html(f.get("title", ""))
        if not title or not link:
            continue
        summary = _strip_html(f.get("description") or f.get("summary") or f.get("encoded") or f.get("content") or "")
        out.append(
            Article(
                id=url_key(link)[-10:],
                title=title,
                url=link,
                source=feed.name,
                domain=registrable_domain(link),
                tier=feed.tier,
                published=_parse_date(f.get("pubDate") or f.get("published") or f.get("updated")),
                summary=summary[:600],
            )
        )
    return out


def collect(cfg: Config, http: Http, alert=None) -> List[Article]:
    """Fetch every feed. One broken feed never stops the run; mass failure raises an alert."""
    articles: List[Article] = []
    failed = []
    for feed in cfg.sources.feeds:
        try:
            r = http.get(feed.url, attempts=2)
            items = parse_feed(r.content, feed)[: cfg.sources.max_per_feed]
            articles.extend(items)
            log.info("feed %-24s %3d items", feed.name, len(items))
        except Exception as e:
            failed.append(feed.name)
            log.warning("feed %s failed: %s", feed.name, e)
    if failed and alert:
        level = "error" if len(failed) > len(cfg.sources.feeds) / 2 else "warn"
        alert(level, f"{len(failed)}/{len(cfg.sources.feeds)} news feeds failed", ", ".join(failed))
    return articles


def _compile(patterns: List[str]) -> List[re.Pattern]:
    return [re.compile(p, re.IGNORECASE if not p.startswith("\\bAI\\b") else 0) for p in patterns]


def relevance(a: Article, cfg: Config) -> float:
    """0 if not about AI *and* energy; otherwise a positive score."""
    kw = cfg.sources.keywords
    head = f"{a.title}. {a.summary}"
    hay = f"{head} {a.text[:4000]}"
    ai_pats = _compile(kw.ai)
    ai = sum(1 for p in ai_pats if p.search(hay))
    ai_head = sum(1 for p in ai_pats if p.search(head))
    en = sum(1 for p in _compile(kw.energy) if p.search(hay))
    # AI named in the headline/summary is enough; AI found only in the body must show up under 2+ different keywords
    if en == 0 or ai == 0 or (ai_head == 0 and ai < 2):
        return 0.0
    boost = sum(1 for b in kw.boost if norm_text(b) in norm_text(hay))
    title_hits = sum(1 for p in _compile(kw.ai + kw.energy) if p.search(a.title))
    return 1.0 + 0.4 * min(ai, 3) + 0.3 * min(en, 3) + 1.0 * boost + 0.3 * title_hits


def _title_tokens(a: Article) -> set:
    return {t for t in re.findall(r"[a-z0-9]+", norm_text(a.title)) if t not in _STOP and len(t) > 2}


_GENERIC_CAPS = set(
    "the this that these those according monday tuesday wednesday thursday friday saturday sunday january february march april "
    "may june july august september october november december read more new why how what when who analysts engineers company".split()
)


def _entity_tokens(a: Article) -> set:
    """Proper-noun-ish words and numbers from the headline, summary and lead: what two reports of one event share
    even when their headlines are worded differently."""
    blob = f"{a.title}. {a.summary}. {a.text[:600]}"
    caps = {t.lower() for t in re.findall(r"\b[A-Z][A-Za-z0-9\-]{2,}\b", blob)} - _GENERIC_CAPS
    nums = set(re.findall(r"\b\d[\d.,]*\b", blob))
    return caps | nums


def _same_event(a: Article, b: Article, threshold: float) -> bool:
    if jaccard(_title_tokens(a), _title_tokens(b)) >= threshold:
        return True
    ea, eb = _entity_tokens(a), _entity_tokens(b)
    shared = ea & eb
    if len(shared) < 3 or not ea or not eb:
        return False
    return len(shared) / min(len(ea), len(eb)) >= max(0.35, threshold - 0.03)


def cluster_articles(arts: List[Article], threshold: float) -> List[Cluster]:
    """Greedy single-link clustering of articles describing the same event."""
    clusters: List[List[Article]] = []
    for a in arts:
        for c in clusters:
            if any(_same_event(a, b, threshold) for b in c):
                c.append(a)
                break
        else:
            clusters.append([a])
    return [Cluster(id=c[0].id, articles=c) for c in clusters]


def score_cluster(c: Cluster, cfg: Config) -> float:
    now = datetime.now(timezone.utc)
    rel = max(relevance(a, cfg) for a in c.articles)
    domains = len({a.domain for a in c.articles})
    tier1 = sum(1 for a in c.articles if a.tier == 1)
    newest = max((a.published for a in c.articles if a.published), default=None)
    age_h = (now - newest).total_seconds() / 3600 if newest else 24
    recency = max(0.0, 1.0 - age_h / max(1, cfg.run.lookback_hours))
    return round(rel + 2.0 * (domains - 1) + 0.8 * tier1 + 1.2 * recency, 3)


def is_excluded(a: Article, cfg: Config) -> bool:
    """Sponsored posts, ads, webinars etc. are never news and must never become a Reel."""
    pats = cfg.sources.exclude_title_patterns
    return any(re.search(p, a.title, re.IGNORECASE) for p in pats)


def _meta(html: str, prop: str) -> str:
    for pat in (rf'<meta[^>]+(?:property|name)=["\']{prop}["\'][^>]*content=["\']([^"\']+)',
                rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\']{prop}["\']'):
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            return _strip_html(m.group(1))
    return ""


def article_from_url(url: str, cfg: Config, http: Http) -> Article:
    """Manual mode: build an Article from a page the operator chose. Fails clearly if the site blocks scripts."""
    try:
        html = http.get(url, attempts=2, headers={"Accept": "text/html"}).text
    except PipelineError as e:
        raise PermanentError(
            f"Could not read {url}. The site probably blocks automated readers ({str(e)[:80]}). "
            f"Choose another outlet's article about the same news."
        ) from e
    text = extract_article_text(html)
    if len(text) < cfg.factcheck.min_text_chars:
        raise PermanentError(f"Only {len(text)} characters of article text could be read from {url}; it may be paywalled or script-rendered.")
    title = _meta(html, "og:title") or _strip_html((re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL) or [None, ""])[1])
    domain = registrable_domain(url)
    known = next((f for f in cfg.sources.feeds if registrable_domain(f.url) == domain), None)
    return Article(
        id=url_key(url)[-10:], title=title or domain, url=url,
        source=known.name if known else (_meta(html, "og:site_name") or domain),
        domain=domain, tier=known.tier if known else 2,
        published=datetime.now(timezone.utc), summary=text[:300], text=text,
    )


def cluster_from_urls(urls: List[str], cfg: Config, http: Http) -> Cluster:
    arts = [article_from_url(u, cfg, http) for u in urls]
    return Cluster(id=arts[0].id, articles=arts, score=99.0)


def _energy_hit(a: Article, cfg: Config) -> bool:
    hay = f"{a.title}. {a.summary}"
    return any(p.search(hay) for p in _compile(cfg.sources.keywords.energy))


def deep_scan(cfg: Config, articles: List[Article], state: State, http: Http) -> int:
    """Energy articles whose headline/summary never mention AI may still be AI stories (the body says so).
    Fetch the body of the newest such articles (polite, capped) so `relevance` can judge them. Returns #fetched."""
    limit = cfg.sources.deep_scan_limit
    if limit <= 0:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(hours=cfg.run.lookback_hours)
    pool = [
        a for a in articles
        if not a.text and (not a.published or a.published >= cutoff) and not state.is_seen(a)
        and relevance(a, cfg) <= 0 and _energy_hit(a, cfg)
    ]
    pool.sort(key=lambda a: a.published or cutoff, reverse=True)
    n, blocked = 0, set()
    for a in pool[:limit]:
        if a.domain in blocked:            # the site refuses scripts (403/405...): do not keep knocking, do not bypass
            continue
        try:
            r = http.get(a.url, attempts=1, headers={"Accept": "text/html"})
            body = extract_article_text(r.text)
            if len(body) >= 200:
                a.text = body
            n += 1
        except PermanentError:
            blocked.add(a.domain)
            log.info("deep scan: %s blocks automated reading; using feed summaries for it", a.domain)
        except Exception as e:
            log.info("deep scan: could not read %s (%s)", a.url, e)
        time.sleep(0.4)
    log.info("deep scan: read %d energy articles to look for AI coverage in the body", n)
    return n


def candidates(cfg: Config, articles: List[Article], state: State, http: Optional[Http] = None) -> List[Cluster]:
    """Filter by window/relevance/novelty, cluster, score and sort best-first."""
    if http is not None:
        deep_scan(cfg, articles, state, http)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=cfg.run.lookback_hours)
    fresh, seen_urls = [], set()
    for a in articles:
        if a.published and a.published < cutoff:
            continue
        if a.url in seen_urls or state.is_seen(a):
            continue
        if is_excluded(a, cfg) or relevance(a, cfg) <= 0:
            continue
        seen_urls.add(a.url)
        fresh.append(a)
    clusters = cluster_articles(fresh, cfg.sources.cluster_threshold)
    for c in clusters:
        c.score = score_cluster(c, cfg)
    return sorted(clusters, key=lambda c: c.score, reverse=True)


# ---- article body extraction (stdlib only) -----------------------------------------------------
class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "nav", "footer", "aside", "header", "form", "noscript", "svg"}

    def __init__(self):
        super().__init__()
        self.skip = 0
        self.in_p = False
        self.in_article = 0
        self.buf: List[str] = []
        self.paras: List[str] = []
        self.article_paras: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "article":
            self.in_article += 1
        elif tag == "p" and not self.skip:
            self.in_p, self.buf = True, []

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag == "article" and self.in_article:
            self.in_article -= 1
        elif tag == "p" and self.in_p:
            self.in_p = False
            t = re.sub(r"\s+", " ", "".join(self.buf)).strip()
            if len(t) >= 40:
                self.paras.append(t)
                if self.in_article:
                    self.article_paras.append(t)

    def handle_data(self, data):
        if self.in_p and not self.skip:
            self.buf.append(data)


def extract_article_text(html: str, limit: int = 12000) -> str:
    p = _TextExtractor()
    p.feed(html)
    paras = p.article_paras or p.paras
    return "\n".join(paras)[:limit]


def ensure_text(a: Article, http: Http) -> Article:
    """Populate a.text (full body when reachable, otherwise the feed summary). Never raises."""
    if a.text:
        return a
    try:
        r = http.get(a.url, attempts=2, headers={"Accept": "text/html"})
        a.text = extract_article_text(r.text)
    except Exception as e:
        log.info("could not fetch %s (%s); using feed summary", a.url, e)
    if len(a.text) < 200:
        a.text = a.summary
    return a
