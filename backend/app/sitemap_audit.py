"""Sitemap-wide page audit helpers: discover URLs, run page-local agents, merge ratings."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

from app.agents.base import AgentContext, BaseAgent
from app.agents.geo_agents import (
    AiStructuredDataAgent,
    AnswerabilityAgent,
    CitabilityAgent,
    EntityClarityAgent,
    ExtractabilityAgent,
    MultimodalAgent,
)
from app.agents.seo_agents import OnPageAgent, StructuredDataAgent, TechnicalAgent
from app.clients import Clients
from app.crawl import Fetcher, PageContext, normalize_crawl_url, registrable_host
from app.models import PageAuditSummary, ParameterResult, Rating, Report, SitemapCoverage
from app.scoring import score_report

ProgressCallback = Callable[[str], Awaitable[None] | None]


def build_page_local_agents() -> list[BaseAgent]:
    """Agents whose signals are page-local and should run for every sitemap URL."""
    return [
        OnPageAgent(),
        TechnicalAgent(),
        StructuredDataAgent(),
        AnswerabilityAgent(),
        ExtractabilityAgent(),
        CitabilityAgent(),
        AiStructuredDataAgent(),
        EntityClarityAgent(),
        MultimodalAgent(),
    ]


_RATING_RANK = {
    Rating.NOT_MEETING: 0,
    Rating.PARTIAL: 1,
    Rating.MEETING: 2,
    Rating.NOT_MEASURED: 3,
    Rating.MANUAL: 4,
    Rating.NOT_APPLICABLE: 5,
}


def _worse(a: Rating, b: Rating) -> Rating:
    return a if _RATING_RANK.get(a, 99) <= _RATING_RANK.get(b, 99) else b


def _path_key(url: str) -> str:
    parsed = urlparse(url)
    return (parsed.path.rstrip("/") or "/").lower()


def _same_host(a: str, b: str) -> bool:
    return registrable_host(urlparse(a).netloc) == registrable_host(urlparse(b).netloc)


# Site-level / landing-page presence checks. If the homepage already Meeting,
# do not let a thin interior template flip the report to Not Meeting.
_LANDING_PRESENCE_PARAMS = {
    "E-E-A-T signals on-page",
    "Author + credentials",
    "Word count / content depth",
    "Keyword usage",
    "LSI / semantic coverage",
    "Outbound link quality",
    "FAQ section",
    "Lists & tables",
    "Concise top answer",
    "TL;DR / summary box",
    "Definition blocks",
    "Disclaimer / methodology",
    "Authority score",
    "Citation likelihood",
    "Conversational phrasing",
    "Featured snippet shape",
    "Statistics & data",
    "Question-phrased headings",
    "Content freshness signals",
    "Publish + updated dates",
    "Table of contents",
    "Pagination handling",
    "XML sitemap index",
    "HTTP/2 or HTTP/3",
    "Certificate hostname",
    "Schema.org JSON-LD",
    "Rich result eligibility",
    "Breadcrumb schema",
    "Organization schema",
    "Organization alternate names",
    "Named entities marked up",
    "Title tag",
    "Meta description",
    "OG / Twitter cards",
}

# If any sitemap page Meetings these, do not keep a homepage miss.
_BEST_WINS_PARAMS = {
    "FAQPage schema",
    "Article schema",
}

# Site-level N/A on the landing page must not be overwritten by an interior page.
_KEEP_LANDING_NA_PARAMS = {
    "Wikidata / Wikipedia entity",
    "Sitelinks searchbox",
    "Step-by-step answers",
    "Comparison answers",
    "Code blocks / data blocks",
    "Glossary page",
    "Press mentions & awards",
    "Expert review signals",
}


_SITEMAP_NOTE_RE = re.compile(r"\s*\[Also on \d+ sitemap page\(s\):[^\]]*\]\s*$", re.I)


def _strip_sitemap_note(detail: str) -> str:
    """Remove a previously attached compact sitemap-coverage note."""
    return _SITEMAP_NOTE_RE.sub("", detail or "").strip()


def _compact_sitemap_note(failures: list[dict], *, sample: int = 3) -> str:
    """Short multi-page note for detail/PDF (full list stays in evidence)."""
    paths: list[str] = []
    seen: set[str] = set()
    for item in failures:
        url = str((item or {}).get("url") or "")
        if not url:
            continue
        path = urlparse(url).path or "/"
        if path in seen:
            continue
        seen.add(path)
        paths.append(path)
    if not paths:
        return ""
    shown = paths[:sample]
    more = len(paths) - len(shown)
    note = f"Also on {len(paths)} sitemap page(s): {', '.join(shown)}"
    if more > 0:
        note += f" (+{more} more)"
    return note


def merge_page_results_into_report(
    report: Report,
    page_url: str,
    page_params: list[ParameterResult],
) -> None:
    """Merge page-local parameter ratings into the landing report (worst rating wins).

    Keeps detail/recommendation PDF-safe: store full per-URL failures in evidence and
    only attach a short coverage note to detail (never concatenate every page's text).
    """
    by_name = {p.name: p for p in page_params}
    for category in report.categories:
        for param in category.parameters:
            other = by_name.get(param.name)
            if other is None:
                continue
            if param.name in _BEST_WINS_PARAMS and other.rating == Rating.MEETING:
                if param.rating != Rating.MEETING:
                    param.rating = Rating.MEETING
                    param.recommendation = ""
                    evidence = dict(param.evidence or {})
                    evidence["sitemap_best_win"] = page_url
                    param.evidence = evidence
                    path = urlparse(page_url).path or "/"
                    base = _strip_sitemap_note(other.detail or param.detail)
                    param.detail = f"{base} [found on {path}]".strip()
                continue
            if (
                param.rating == Rating.NOT_APPLICABLE
                and other.is_scored
                and param.name not in _KEEP_LANDING_NA_PARAMS
            ):
                param.rating = other.rating
                param.recommendation = other.recommendation
                param.detail = other.detail or param.detail
            if not other.is_scored or not param.is_scored:
                continue
            if (
                param.name in _LANDING_PRESENCE_PARAMS
                and param.rating == Rating.MEETING
            ):
                continue
            merged = _worse(param.rating, other.rating)
            if merged != param.rating:
                param.rating = merged
            # Record coverage even when the landing page already has the same rating.
            if other.rating not in (Rating.NOT_MEETING, Rating.PARTIAL):
                continue
            evidence = dict(param.evidence or {})
            failed = list(evidence.get("sitemap_page_failures") or [])
            if not any(f.get("url") == page_url for f in failed if isinstance(f, dict)):
                failed.append(
                    {
                        "url": page_url,
                        "rating": other.rating.value,
                        "detail": (other.detail or "")[:240],
                    }
                )
            evidence["sitemap_page_failures"] = failed[:50]
            param.evidence = evidence
            base = _strip_sitemap_note(param.detail)
            note = _compact_sitemap_note(failed)
            param.detail = f"{base} [{note}]".strip() if base else note
            # Keep a single primary recommendation — do not append per-page fix text.


def _bucket_score(params: list[ParameterResult]) -> tuple[float, int, int]:
    scored = [p for p in params if p.is_scored]
    if not scored:
        return 0.0, 0, 0
    credit = sum(
        1.0 if p.rating == Rating.MEETING else 0.5 if p.rating == Rating.PARTIAL else 0.0
        for p in scored
    )
    score = round(100.0 * credit / len(scored), 1)
    not_meeting = sum(1 for p in scored if p.rating == Rating.NOT_MEETING)
    partial = sum(1 for p in scored if p.rating == Rating.PARTIAL)
    return score, not_meeting, partial


def discover_sitemap_audit_urls(primary: PageContext) -> list[str]:
    """Ordered unique same-host page URLs: landing first, then sitemap page_urls."""
    primary_url = normalize_crawl_url(primary.final_url or primary.url)
    discovered: list[str] = []
    seen: set[str] = set()
    for url in [primary_url, *(primary.sitemap.page_urls or primary.sitemap.locs or [])]:
        norm = normalize_crawl_url(url)
        if not norm or norm in seen or not _same_host(norm, primary_url):
            continue
        seen.add(norm)
        discovered.append(norm)
    return discovered


async def audit_sitemap_pages(
    *,
    primary: PageContext,
    fetcher: Fetcher,
    clients: Clients,
    connection: dict | None,
    seo_report: Report,
    geo_report: Report,
    settings,
    on_progress: ProgressCallback | None = None,
    run_agent,
) -> tuple[SitemapCoverage, list[PageAuditSummary]]:
    """Fully audit every sitemap page URL with page-local SEO/GEO agents."""

    async def emit(message: str) -> None:
        if on_progress is None:
            return
        maybe = on_progress(message)
        if asyncio.iscoroutine(maybe):
            await maybe

    discovered = discover_sitemap_audit_urls(primary)
    primary_url = discovered[0] if discovered else normalize_crawl_url(primary.final_url or primary.url)
    primary_path = _path_key(primary_url)
    max_pages = max(1, int(settings.sitemap_audit_max_pages))
    ordered = discovered[:max_pages]
    skipped = max(0, len(discovered) - max_pages)

    coverage = SitemapCoverage(
        total=len(discovered),
        audited=0,
        failed=0,
        skipped=skipped,
        sitemap_url=primary.sitemap.url or "",
    )
    summaries: list[PageAuditSummary] = []

    landing_not_meeting = sum(
        1
        for cat in (*seo_report.categories, *geo_report.categories)
        for p in cat.parameters
        if p.rating == Rating.NOT_MEETING
    )
    landing_partial = sum(
        1
        for cat in (*seo_report.categories, *geo_report.categories)
        for p in cat.parameters
        if p.rating == Rating.PARTIAL
    )
    summaries.append(
        PageAuditSummary(
            url=primary_url,
            status_code=primary.status_code or 0,
            title=primary.title or "",
            seo_score=seo_report.score,
            geo_score=geo_report.score,
            not_meeting=landing_not_meeting,
            partial=landing_partial,
        )
    )
    coverage.audited = 1

    children = [u for u in ordered if _path_key(u) != primary_path]
    if not children or not getattr(settings, "enable_sitemap_full_audit", True):
        await emit(f"Sitemap coverage: {coverage.audited}/{coverage.total} pages audited")
        return coverage, summaries

    agents = build_page_local_agents()
    sem = asyncio.Semaphore(max(1, int(settings.sitemap_audit_concurrency)))
    completed = 0
    lock = asyncio.Lock()

    async def audit_one(page_url: str) -> PageAuditSummary:
        nonlocal completed
        async with sem:
            try:
                page = await fetcher.fetch_page_only(page_url, seed=primary)
                if (page.status_code or 0) >= 400 and not (page.html or "").strip():
                    async with lock:
                        coverage.failed += 1
                        completed += 1
                        await emit(f"Auditing sitemap pages ({completed}/{len(children)})…")
                    return PageAuditSummary(
                        url=page_url,
                        status_code=page.status_code or 0,
                        error=f"http_{page.status_code}",
                    )

                ctx = AgentContext(page=page, clients=clients, connection=connection)
                outcomes = await asyncio.gather(*(run_agent(agent, ctx) for agent in agents))

                for agent, rows in zip(agents, outcomes):
                    if agent.kind == "seo":
                        merge_page_results_into_report(seo_report, page_url, rows)
                    else:
                        merge_page_results_into_report(geo_report, page_url, rows)

                seo_params = [
                    p for agent, rows in zip(agents, outcomes) if agent.kind == "seo" for p in rows
                ]
                geo_params = [
                    p for agent, rows in zip(agents, outcomes) if agent.kind == "geo" for p in rows
                ]
                seo_s, nm_seo, partial_seo = _bucket_score(seo_params)
                geo_s, nm_geo, partial_geo = _bucket_score(geo_params)

                async with lock:
                    coverage.audited += 1
                    completed += 1
                    await emit(f"Auditing sitemap pages ({completed}/{len(children)})…")
                return PageAuditSummary(
                    url=page.final_url or page_url,
                    status_code=page.status_code or 0,
                    title=page.title or "",
                    seo_score=seo_s,
                    geo_score=geo_s,
                    not_meeting=nm_seo + nm_geo,
                    partial=partial_seo + partial_geo,
                )
            except Exception as exc:
                async with lock:
                    coverage.failed += 1
                    completed += 1
                    await emit(f"Auditing sitemap pages ({completed}/{len(children)})…")
                return PageAuditSummary(url=page_url, error=str(exc)[:200])

    await emit(f"Auditing sitemap pages (0/{len(children)})…")
    summaries.extend(await asyncio.gather(*(audit_one(u) for u in children)))

    score_report(seo_report)
    score_report(geo_report)

    await emit(
        f"Sitemap coverage: {coverage.audited}/{coverage.total} pages audited"
        + (f", {coverage.failed} failed" if coverage.failed else "")
    )
    return coverage, summaries
