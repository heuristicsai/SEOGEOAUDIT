"""The agent framework and every helper an agent needs.

Combined here so an agent module only ever imports from two places: this file
(framework + helpers) and `app.models` (enums + result type). Contents:
  1. AgentContext + BaseAgent      - the contract every agent implements
  2. Result factories              - scored / manual / not_measured / llm_scored
  3. PSI accessors                 - read values out of a PageSpeed Insights payload
  4. JSON-LD query helpers         - inspect parsed structured data
"""

from __future__ import annotations  # Forward references for typing

import json  # Cheap containment checks over JSON-LD blocks
import re  # Credential / attribution pattern matching
from abc import ABC, abstractmethod  # Abstract base class machinery
from dataclasses import dataclass  # Lightweight context container

from app.clients import Clients  # External clients passed to agents
from app.crawl import PageContext  # The shared page signals
from app.models import (  # Enums + the per-parameter result type
    Confidence,
    DetectionMethod,
    Priority,
    Rating,
    ParameterResult,
)


# ============================================================================
# 1. AgentContext + BaseAgent
# ============================================================================


@dataclass
class AgentContext:
    """Everything an agent needs to do its job, bundled into one object."""

    page: PageContext  # All crawled/parsed signals for the audited page
    clients: Clients  # External API clients (Gemini, PSI, Serper, ...)
    connection: dict | None  # {gsc_site_url, ga4_property_id} when connected, else None

    @property
    def is_connected(self) -> bool:
        """Whether the audited domain is a connected GA4/GSC property."""
        return self.connection is not None  # Connected when registry info is present


class BaseAgent(ABC):
    """Abstract analysis agent for a single SEO or GEO category."""

    key: str = ""  # Stable machine key (e.g. "crawlability")
    title: str = ""  # Display title (e.g. "Crawlability & Indexability")
    kind: str = ""  # "seo" or "geo"
    weight: float = 1.0  # Category weight in the final score

    @abstractmethod
    async def analyze(self, ctx: AgentContext) -> list[ParameterResult]:
        """Evaluate this category and return its parameter rows.

        Implementations should prefer returning a Not Measured row over raising
        so a single failure cannot blank a category (the orchestrator also wraps
        each agent defensively).
        """
        raise NotImplementedError  # Subclasses provide the real implementation


# ============================================================================
# 2. Result factories
# ============================================================================


def scored(
    name: str,
    what_to_check: str,
    meeting: bool | None,
    method: DetectionMethod,
    *,
    partial: bool = False,
    detail: str = "",
    recommendation: str = "",
    fix_where: str = "",
    priority: Priority = Priority.MEDIUM,
    effort: str = "Low",
    weight: float = 1.0,
    confidence: Confidence = Confidence.HIGH,
    evidence: dict | None = None,
) -> ParameterResult:
    """Build a scored row from a boolean (or tri-state) pass/fail signal.

    `meeting=True` -> Meeting; `partial=True` -> Partial; otherwise Not Meeting.
    A recommendation/priority is attached only when the parameter is not Meeting.
    """
    # Decide the rating from the boolean inputs
    if meeting:  # Clearly satisfied
        rating = Rating.MEETING  # Full credit
    elif partial:  # Partially satisfied
        rating = Rating.PARTIAL  # Half credit
    else:  # Not satisfied
        rating = Rating.NOT_MEETING  # Zero credit

    return ParameterResult(  # Construct the uniform result row
        name=name,  # Parameter name
        what_to_check=what_to_check,  # Ideal-state description
        rating=rating,  # Computed rating
        method=method,  # Detection method
        confidence=confidence,  # Confidence label
        weight=weight,  # Category-relative weight
        detail=detail,  # Evidence string
        # Only attach a fix when there is room to improve
        recommendation=recommendation if rating != Rating.MEETING else "",
        fix_where=fix_where if rating != Rating.MEETING else "",
        priority=priority if rating != Rating.MEETING else None,  # Priority only when actionable
        effort=effort if rating != Rating.MEETING else "",  # Effort only when actionable
        evidence=evidence or {},  # Structured evidence for the UI
    )


def manual(
    name: str,
    what_to_check: str,
    reason: str,
    *,
    recommendation: str = "",
) -> ParameterResult:
    """Build a Manual row: shown in the report but excluded from the score."""
    return ParameterResult(
        name=name,  # Parameter name
        what_to_check=what_to_check,  # Ideal-state description
        rating=Rating.MANUAL,  # Excluded from the denominator
        method=DetectionMethod.MANUAL,  # Requires data the tool cannot obtain
        confidence=Confidence.NONE,  # Not measured
        detail=reason,  # Why it cannot be measured automatically
        recommendation=recommendation or reason,  # Specific guidance (shown in the UI)
    )


def first_party_empty(
    name: str,
    what_to_check: str,
    detail: str,
    *,
    recommendation: str = "",
) -> ParameterResult:
    """Connected first-party source responded but has no data for this page (excluded from score)."""
    return ParameterResult(
        name=name,
        what_to_check=what_to_check,
        rating=Rating.NOT_MEASURED,
        method=DetectionMethod.FIRST_PARTY,
        confidence=Confidence.NONE,
        detail=detail,
        recommendation=recommendation or detail,
    )


def not_applicable(
    name: str,
    what_to_check: str,
    method: DetectionMethod,
    reason: str,
    *,
    recommendation: str = "",
) -> ParameterResult:
    """Build a Not Applicable row: check does not apply to this page (excluded)."""
    return ParameterResult(
        name=name,
        what_to_check=what_to_check,
        rating=Rating.NOT_APPLICABLE,
        method=method,
        confidence=Confidence.HIGH,
        detail=reason,
        recommendation=recommendation or reason,
    )


def not_measured(
    name: str,
    what_to_check: str,
    method: DetectionMethod,
    reason: str,
) -> ParameterResult:
    """Build a Not Measured row: an automated check could not run (excluded)."""
    return ParameterResult(
        name=name,  # Parameter name
        what_to_check=what_to_check,  # Ideal-state description
        rating=Rating.NOT_MEASURED,  # Excluded from the score
        method=method,  # The method that was attempted
        confidence=Confidence.NONE,  # Nothing was measured
        detail=reason,  # Why the check could not run (e.g. missing key)
    )


def rating_from_llm(verdict: dict) -> Rating | None:
    """Map a Gemini judge() verdict's rating string onto our Rating enum.

    Returns None when the verdict is empty/unrecognised so the caller can fall
    back to a heuristic or mark the parameter Not Measured.
    """
    value = (verdict or {}).get("rating", "").strip().lower()  # Normalise the rating string
    if value == "meeting":  # Exact match
        return Rating.MEETING  # Full credit
    if value == "partial":  # Exact match
        return Rating.PARTIAL  # Half credit
    if value in ("not meeting", "not-meeting", "notmeeting"):  # Tolerate punctuation variants
        return Rating.NOT_MEETING  # Zero credit
    return None  # Unrecognised/empty verdict


async def llm_scored(
    name: str,
    what_to_check: str,
    *,
    gemini,  # GeminiClient (untyped to avoid importing the class here)
    signal: str,
    fallback_meeting: bool,
    fallback_detail: str = "",
    recommendation: str = "",
    priority: Priority = Priority.MEDIUM,
    effort: str = "Low",
    weight: float = 1.0,
    crawl_meeting: bool = False,
    crawl_detail: str = "",
) -> ParameterResult:
    """Judge a parameter with Gemini, falling back to a heuristic boolean.

    When `crawl_meeting` is True, crawl evidence already proves the signal
    (Gemini must not invent a Not Meeting / 'add this' fix).
    """
    if crawl_meeting:
        return scored(
            name,
            what_to_check,
            meeting=True,
            method=DetectionMethod.CRAWL,
            detail=crawl_detail or fallback_detail or "Crawl evidence present on the page.",
            confidence=Confidence.HIGH,
            weight=weight,
        )
    verdict = await gemini.judge(signal) if getattr(gemini, "enabled", False) else {}  # Ask Gemini
    rating = rating_from_llm(verdict)  # Try to map the verdict to a Rating
    if rating is not None:  # Gemini gave a usable verdict
        return ParameterResult(
            name=name,  # Parameter name
            what_to_check=what_to_check,  # Ideal-state description
            rating=rating,  # LLM-derived rating
            method=DetectionMethod.LLM,  # Detected via Gemini judgement
            confidence=Confidence.MEDIUM,  # LLM judgement is medium confidence
            weight=weight,  # Category-relative weight
            detail=verdict.get("detail", "")[:300],  # Evidence from Gemini (bounded)
            recommendation=(verdict.get("recommendation", "") or recommendation)
            if rating != Rating.MEETING
            else "",  # Use Gemini's fix, else the supplied default
            priority=priority if rating != Rating.MEETING else None,  # Priority when actionable
            effort=effort if rating != Rating.MEETING else "",  # Effort when actionable
        )
    # Gemini unavailable/failed: fall back to the deterministic heuristic
    return scored(
        name,
        what_to_check,
        fallback_meeting,  # Heuristic decides Meeting vs Not Meeting
        DetectionMethod.CRAWL,  # Heuristic relies on crawl signals
        detail=fallback_detail or "Heuristic fallback (Gemini unavailable).",  # Note the fallback
        recommendation=recommendation,  # Supplied default fix
        priority=priority,  # Supplied default priority
        effort=effort,  # Supplied default effort
        weight=weight,  # Category-relative weight
        confidence=Confidence.LOW,  # Heuristic fallback is low confidence
    )


# ============================================================================
# 3. PSI accessors (read values from a PageSpeed Insights payload)
# ============================================================================


def lighthouse(psi: dict) -> dict:
    """Return the lighthouseResult object ({} when absent)."""
    return (psi or {}).get("lighthouseResult", {})  # Top-level Lighthouse container


def category_score(psi: dict, category: str) -> float | None:
    """Return a Lighthouse category score 0-100 (None when missing).

    `category` is one of performance|accessibility|best-practices|seo.
    """
    cats = lighthouse(psi).get("categories", {})  # All category scores
    raw = cats.get(category, {}).get("score")  # Score is 0..1 or None
    return round(raw * 100, 1) if isinstance(raw, (int, float)) else None  # Scale to 0-100


def audit_numeric(psi: dict, audit_id: str) -> float | None:
    """Return an audit's numericValue (e.g. LCP ms) or None when missing."""
    audits = lighthouse(psi).get("audits", {})  # All Lighthouse audits
    value = audits.get(audit_id, {}).get("numericValue")  # Numeric result of the audit
    return value if isinstance(value, (int, float)) else None  # Guard against missing values


def audit_score(psi: dict, audit_id: str, *fallback_ids: str) -> float | None:
    """Return an audit's 0..1 score or None when missing.

    Lighthouse 13 renamed several audits to *-insight ids; callers can pass
    fallbacks so a live PSI payload still scores instead of Not Measured.
    """
    audits = lighthouse(psi).get("audits", {})
    for key in (audit_id, *fallback_ids):
        value = audits.get(key, {}).get("score")
        if isinstance(value, (int, float)):
            return value
    return None


def crux_metric(psi: dict, metric: str) -> dict:
    """Return a CrUX field-data metric block ({} when absent).

    `metric` examples: LARGEST_CONTENTFUL_PAINT_MS, CUMULATIVE_LAYOUT_SHIFT_SCORE,
    INTERACTION_TO_NEXT_PAINT, EXPERIMENTAL_TIME_TO_FIRST_BYTE.
    """
    loading = (psi or {}).get("loadingExperience", {})  # Field (CrUX) experience block
    return loading.get("metrics", {}).get(metric, {})  # The requested metric block or {}


# ============================================================================
# 4. JSON-LD query helpers (inspect parsed structured data on a PageContext)
# ============================================================================


# schema.org parents so MedicalClinic counts as LocalBusiness / Organization.
_SCHEMA_PARENTS: dict[str, set[str]] = {
    "MedicalClinic": {"MedicalClinic", "MedicalBusiness", "LocalBusiness", "Organization", "MedicalOrganization"},
    "MedicalOrganization": {"MedicalOrganization", "Organization"},
    "MedicalBusiness": {"MedicalBusiness", "LocalBusiness", "Organization"},
    "Physician": {"Physician", "MedicalBusiness", "LocalBusiness", "Organization"},
    "Dentist": {"Dentist", "MedicalBusiness", "LocalBusiness", "Organization"},
    "Hospital": {"Hospital", "MedicalOrganization", "LocalBusiness", "Organization"},
    "Pharmacy": {"Pharmacy", "MedicalBusiness", "LocalBusiness", "Organization"},
    "LocalBusiness": {"LocalBusiness", "Organization"},
    "ProfessionalService": {"ProfessionalService", "LocalBusiness", "Organization"},
    "HealthAndBeautyBusiness": {"HealthAndBeautyBusiness", "LocalBusiness", "Organization"},
    "BlogPosting": {"BlogPosting", "Article", "CreativeWork"},
    "NewsArticle": {"NewsArticle", "Article", "CreativeWork"},
    "ScholarlyArticle": {"ScholarlyArticle", "Article", "CreativeWork"},
    "TechArticle": {"TechArticle", "Article", "CreativeWork"},
    "Article": {"Article", "CreativeWork"},
}


def _short_schema_type(value: str) -> str:
    text = str(value or "").strip()
    return text.rsplit("/", 1)[-1] if text else ""


def expand_schema_types(types: set[str]) -> set[str]:
    """Add schema.org parent types (MedicalClinic → Organization)."""
    out = set()
    for raw in types:
        name = _short_schema_type(raw)
        if not name:
            continue
        out.add(name)
        out.update(_SCHEMA_PARENTS.get(name, ()))
    return out


def jsonld_types(page: PageContext) -> set[str]:
    """Return declared @type values plus schema.org parent types."""
    types: set[str] = set()
    for block in page.jsonld:
        value = block.get("@type")
        if isinstance(value, str):
            types.add(_short_schema_type(value))
        elif isinstance(value, list):
            types.update(_short_schema_type(str(v)) for v in value)
    return expand_schema_types({t for t in types if t})


def type_present(page: PageContext, type_name: str) -> bool:
    """True if any JSON-LD block is `type_name` or a known subtype."""
    return type_name in jsonld_types(page)


def _jsonld_type_set(block: dict) -> set[str]:
    value = block.get("@type")
    if isinstance(value, str):
        raw = {value}
    elif isinstance(value, list):
        raw = {str(v) for v in value}
    else:
        raw = set()
    return expand_schema_types(raw)


def organization_schema_blocks(page: PageContext) -> list[dict]:
    """JSON-LD blocks that are Organization or a known subtype (e.g. MedicalClinic)."""
    return [block for block in page.jsonld if "Organization" in _jsonld_type_set(block)]


def _norm_brand(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def brand_in_text(brand: str, text: str) -> bool:
    """True when the full normalized brand string appears in `text`."""
    needle = _norm_brand(brand)
    haystack = _norm_brand(text)
    return bool(needle) and needle in haystack


def schema_organization_name(page: PageContext) -> str:
    for block in organization_schema_blocks(page):
        name = block.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return ""


def schema_alternate_names(page: PageContext) -> list[str]:
    names: list[str] = []
    for block in organization_schema_blocks(page):
        alt = block.get("alternateName")
        if isinstance(alt, str) and alt.strip():
            names.append(alt.strip())
        elif isinstance(alt, list):
            names.extend(str(item).strip() for item in alt if str(item).strip())
    return names


def page_brand_name(page: PageContext) -> str:
    """Organization schema name, then Open Graph site name."""
    schema_name = schema_organization_name(page)
    if schema_name:
        return schema_name
    og = (page.meta_tags or {}).get("og:site_name") or ""
    return og.strip()


def block_mentions(page: PageContext, needle: str) -> bool:
    """Return True if any JSON-LD block contains `needle` anywhere in its values."""
    needle_l = needle.lower()  # Case-insensitive comparison
    for block in page.jsonld:  # Iterate JSON-LD blocks
        try:  # Serialisation can rarely fail on exotic content
            if needle_l in json.dumps(block).lower():  # Substring match over the serialised block
                return True  # Found
        except Exception:  # Non-serialisable block
            continue  # Skip it
    return False  # Not present


# ============================================================================
# 5. On-page E-E-A-T evidence (full page — never the first-N-chars slice alone)
# ============================================================================

# Medical / professional credentials. DO/MD/NP are case-sensitive so everyday
# words like "do" and "need" do not match.
_EEAT_CREDENTIAL_RE = re.compile(
    r"\b(?:Dr\.|D\.O\.|M\.D\.)\b|"
    r"\b(?:MD|DO|DNP|MSN|BSN|RN|NP|PA-C|PhD|PsyD|LCSW|DDS|DMD|OD|DPT|PharmD|MBBS|APRN|FNP)\b|"
    r"\b(?:FNP|APRN|NP|PA|RN|MD|DO)-[A-Z]{2,5}\b"
)
_EEAT_ROLE_RE = re.compile(
    r"\b(?:nurse practitioner|family nurse practitioner|physician|medical doctor)\b",
    re.I,
)
_EEAT_ATTR_RE = re.compile(
    r"(?i)\b(about|our[- ]?team|meet(?:ing)? the|providers?|staff|author|bios?|faculty)\b"
)
_EEAT_PERSON_TYPES = {
    "Person",
    "Physician",
    "Dentist",
    "Podiatrist",
    "Veterinarian",
    "MedicalClinic",
    "PhysicianOffice",
    "Hospital",
    "Pharmacy",
}


def _jsonld_type_names(block: dict) -> set[str]:
    """Return @type values from one JSON-LD block."""
    value = block.get("@type")
    if isinstance(value, str):
        return {value}
    if isinstance(value, list):
        return {str(v) for v in value}
    return set()


def _person_schema_names(page: PageContext) -> list[str]:
    """Return Person / practitioner names declared in JSON-LD."""
    names: list[str] = []
    for block in page.jsonld:
        if not (_jsonld_type_names(block) & _EEAT_PERSON_TYPES):
            continue
        name = block.get("name")
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


_NAV_NOISE = {
    "home", "skip to main content", "loading", "preparing", "book", "call",
    "menu", "open menu", "close", "patient portal",
}

_PLACEHOLDER_RE = re.compile(
    r"we are loading the next page|loading the next page|preparing the page",
    re.I,
)


def is_placeholder_text(text: str) -> bool:
    """True for Next.js / streaming loading fallbacks, not real page copy."""
    return bool(_PLACEHOLDER_RE.search(text or ""))


def is_local_service_hub(page: PageContext) -> bool:
    """Clinic / local-business hubs are not article or ToC pages."""
    if type_present(page, "Article") or type_present(page, "BlogPosting"):
        return False
    if type_present(page, "MedicalClinic") or type_present(page, "LocalBusiness"):
        return True
    text = page.visible_text or ""
    return bool(
        re.search(
            r"hours|mon-fri|primary care|urgent care|wellness clinic|medical clinic",
            text,
            re.I,
        )
    )


def page_heading_texts(page: PageContext) -> list[str]:
    """Flatten h1–h6 texts from the page."""
    texts: list[str] = []
    for values in (page.headings or {}).values():
        texts.extend(v for v in values if v)
    return texts


def page_intro_text(page: PageContext, *, max_words: int = 80) -> str:
    """H1 plus the first real body paragraphs — not nav/chrome visible_text."""
    parts: list[str] = []
    for h1 in (page.headings or {}).get("h1", [])[:2]:
        if h1 and h1.strip():
            parts.append(h1.strip())
    for para in page.paragraphs or []:
        cleaned = " ".join((para or "").split())
        if len(cleaned) < 40:
            continue
        if cleaned.lower() in _NAV_NOISE or is_placeholder_text(cleaned):
            continue
        parts.append(cleaned)
        if len(" ".join(parts).split()) >= max_words:
            break
    if not parts:
        h2s = (page.headings or {}).get("h2", [])[:3]
        parts.extend(h for h in h2s if h)
    return " ".join(parts)


def page_body_sample(page: PageContext, *, limit: int = 2200) -> str:
    """Headings + paragraphs for LLM prompts (avoids a nav-only prefix)."""
    chunks = [page.title or "", page_intro_text(page, max_words=120)]
    chunks.extend(page_heading_texts(page)[:20])
    for para in (page.paragraphs or [])[:18]:
        cleaned = " ".join((para or "").split())
        if len(cleaned) >= 30:
            chunks.append(cleaned)
    return " ".join(chunks)[:limit]


def _significant_tokens(text: str) -> set[str]:
    stop = {
        "the", "and", "for", "with", "from", "that", "this", "your", "our",
        "in", "on", "of", "to", "a", "an", "or", "at", "|", "-", "il",
    }
    return {t for t in re.findall(r"[a-z0-9]{3,}", (text or "").lower()) if t not in stop}


def keyword_signals_present(page: PageContext) -> tuple[bool, str]:
    """True when title/H1/intro share a clear primary keyword."""
    title = page.title or ""
    h1s = (page.headings or {}).get("h1", [])
    h1 = " ".join(h1s)
    intro = page_intro_text(page)
    title_toks = _significant_tokens(title)
    h1_toks = _significant_tokens(h1)
    intro_toks = _significant_tokens(intro)
    overlap = title_toks & h1_toks
    in_intro = bool(h1_toks and (h1_toks & intro_toks or h1.lower() in intro.lower()))
    meeting = bool(title and h1 and (overlap or in_intro))
    detail = f"title/H1 overlap={sorted(overlap)[:8]}, H1 in intro={in_intro}"
    return meeting, detail


_LSI_TOPIC_PATTERNS = (
    ("conditions", re.compile(r"conditions (we )?treat|allergies|cold/?flu|diabetes|urgent care", re.I)),
    ("insurance", re.compile(r"insurance|blue cross|billing|self-pay", re.I)),
    ("provider", re.compile(r"meet (your |the )?provider|our team|nurse practitioner|credentials", re.I)),
    ("hours_location", re.compile(r"hours|mon-fri|get directions|northwest highway", re.I)),
    ("services", re.compile(r"primary care|physicals|chronic care|telehealth|walk-ins", re.I)),
)


def lsi_topics_present(page: PageContext) -> tuple[list[str], str]:
    """Topic clusters already on the page (conditions, insurance, provider, …)."""
    blob = " ".join(
        [
            page.title or "",
            " ".join(page_heading_texts(page)),
            page.visible_text or "",
        ]
    )
    hits = [name for name, pat in _LSI_TOPIC_PATTERNS if pat.search(blob)]
    return hits, f"topic clusters present: {', '.join(hits) or 'none'}"


def visible_faq_questions(page: PageContext) -> list[str]:
    """FAQ-style questions from headings or visible text."""
    questions: list[str] = []
    for heading in page_heading_texts(page):
        if heading.strip().endswith("?") or heading.lower().startswith(
            ("how ", "what ", "why ", "when ", "where ", "do ", "are ", "can ")
        ):
            questions.append(heading.strip())
    for para in page.paragraphs or []:
        text = " ".join((para or "").split())
        if text.endswith("?") and 12 <= len(text) <= 160:
            questions.append(text)
    seen: set[str] = set()
    unique: list[str] = []
    for q in questions:
        key = q.lower()
        if key not in seen:
            seen.add(key)
            unique.append(q)
    return unique


def has_medical_disclaimer(page: PageContext) -> bool:
    """True when emergency / medical-disclaimer copy is on the page."""
    text = (page.visible_text or "").lower()
    markers = (
        "if this is an emergency",
        "call 911",
        "disclaimer",
        "not medical advice",
        "do not use this website",
        "nearest emergency",
    )
    return any(m in text for m in markers)


def local_stat_hits(page: PageContext) -> list[str]:
    """Quantitative facts typical of a local business page ($99, hours, phone)."""
    text = page.visible_text or ""
    hits = [m.group(0) for m in re.finditer(r"\$\d+(?:\.\d+)?(?:\s*/\s*\w+)?", text)]
    hits += [m.group(0) for m in re.finditer(r"\b(?:mon-fri|monday|hours?)\b[^.]{0,40}", text, re.I)]
    hits += [m.group(0) for m in re.finditer(r"\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}", text)]
    hits += [m.group(0) for m in _EEAT_CREDENTIAL_RE.finditer(text)]
    # Keep unique short snippets
    out: list[str] = []
    for hit in hits:
        snippet = " ".join(hit.split())[:80]
        if snippet and snippet not in out:
            out.append(snippet)
        if len(out) >= 6:
            break
    return out


def _heading_texts(page: PageContext) -> list[str]:
    """Alias used by E-E-A-T collection."""
    return page_heading_texts(page)


def collect_eeat_signals(page: PageContext) -> dict:
    """Collect author / credential / About signals from the full page.

    Gemini previously saw only `visible_text[:2000]`, which drops provider bios
    below the fold (the Barrington homepage false negative).
    """
    text = page.visible_text or ""
    headings = _heading_texts(page)
    credential_matches = list(_EEAT_CREDENTIAL_RE.finditer(text)) + list(_EEAT_ROLE_RE.finditer(text))
    credential_hits = [m.group(0) for m in credential_matches]
    heading_hits = [h for h in headings if _EEAT_CREDENTIAL_RE.search(h) or _EEAT_ROLE_RE.search(h)]
    windows = list(heading_hits[:3])
    spans: list[tuple[int, int]] = []
    for match in credential_matches:
        start = max(0, match.start() - 48)
        while start > 0 and not text[start].isspace():
            start -= 1
        end = min(len(text), match.end() + 48)
        while end < len(text) and not text[end - 1].isspace():
            end += 1
        spans.append((start, end))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1] + 12:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    for start, end in merged:
        snippet = " ".join(text[start:end].split())
        if snippet and snippet not in windows:
            windows.append(snippet)
        if len(windows) >= 4:
            break

    attr_headings = [h for h in headings if _EEAT_ATTR_RE.search(h)]
    attr_links: list[str] = []
    for link in page.links:
        blob = f"{link.anchor} {link.url}"
        if not _EEAT_ATTR_RE.search(blob):
            continue
        label = (link.anchor or link.url).strip()
        if label and label not in attr_links:
            attr_links.append(label)
        if len(attr_links) >= 8:
            break

    schema_names = _person_schema_names(page)
    strong = bool(credential_hits or schema_names)
    attribution = bool(attr_headings or attr_links)
    parts: list[str] = []
    if windows:
        parts.append("credentials: " + " | ".join(windows[:3]))
    elif credential_hits:
        parts.append("credentials: " + ", ".join(dict.fromkeys(credential_hits)))
    if schema_names:
        parts.append("schema: " + ", ".join(schema_names[:4]))
    if attr_headings:
        parts.append("headings: " + ", ".join(attr_headings[:4]))
    if attr_links:
        parts.append("attribution links: " + ", ".join(attr_links[:4]))
    detail = "; ".join(parts) if parts else "No author, credential, or About/team signals on the full page."

    evidence_blob = " ".join(
        [
            " ".join(headings[:12]),
            " ".join(windows),
            " ".join(schema_names),
            " ".join(attr_links[:6]),
        ]
    ).strip()
    llm_signal = (
        f"Full-page E-E-A-T evidence (not a truncated prefix): {evidence_blob[:2500] or 'none'}. "
        "Are author, credentials, About/attribution signals present (E-E-A-T)?"
    )
    return {
        "strong": strong,
        "attribution": attribution,
        "detail": detail,
        "llm_signal": llm_signal,
        "credential_hits": credential_hits,
        "schema_names": schema_names,
        "attr_links": attr_links,
        "attr_headings": attr_headings,
    }


async def score_eeat_onpage(page: PageContext, gemini) -> ParameterResult:
    """Score SEO 'E-E-A-T signals on-page' from full-page evidence.

    Named credentials or Person schema → Meeting. About / team / provider
    attribution links or headings also → Meeting (site-level E-E-A-T). Gemini
    is only asked when crawl evidence is empty, and never with a 2k prefix.
    """
    signals = collect_eeat_signals(page)
    if signals["strong"] or signals["attribution"]:
        return scored(
            "E-E-A-T signals on-page",
            "Author bio, credentials, About page, attribution",
            meeting=True,
            method=DetectionMethod.CRAWL,
            detail=signals["detail"],
            confidence=Confidence.HIGH if signals["strong"] else Confidence.MEDIUM,
        )
    return await llm_scored(
        "E-E-A-T signals on-page",
        "Author bio, credentials, About page, attribution",
        gemini=gemini,
        signal=signals["llm_signal"],
        fallback_meeting=False,
        fallback_detail=signals["detail"],
        recommendation="Add author bios, credentials and clear attribution to demonstrate E-E-A-T.",
        priority=Priority.MEDIUM,
    )


async def score_author_credentials(page: PageContext, gemini) -> ParameterResult:
    """Score GEO 'Author + credentials' from full-page evidence."""
    signals = collect_eeat_signals(page)
    if signals["strong"]:
        return scored(
            "Author + credentials",
            "Named author, bio, qualifications visible",
            meeting=True,
            method=DetectionMethod.CRAWL,
            detail=signals["detail"],
        )
    if signals["attribution"]:
        return scored(
            "Author + credentials",
            "Named author, bio, qualifications visible",
            meeting=False,
            partial=True,
            method=DetectionMethod.CRAWL,
            detail=signals["detail"],
            recommendation="Add a named author with a bio and relevant credentials.",
            priority=Priority.MEDIUM,
        )
    return await llm_scored(
        "Author + credentials",
        "Named author, bio, qualifications visible",
        gemini=gemini,
        signal=signals["llm_signal"].replace(
            "Are author, credentials, About/attribution signals present (E-E-A-T)?",
            "Is there a named author with a bio and visible qualifications/credentials?",
        ),
        fallback_meeting=False,
        fallback_detail=signals["detail"],
        recommendation="Add a named author with a bio and relevant credentials.",
        priority=Priority.MEDIUM,
    )
