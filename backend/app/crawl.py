"""Fetch + render + parse the target page into a single shared `PageContext`.

This module owns all page I/O and all DOM-to-data extraction:
  1. PageContext  - the data object every agent reads from
  2. parser       - pure BeautifulSoup -> structured fields (no I/O)
  3. Fetcher      - Cloudflare-aware fetch ladder for the site family
                    (httpx → browser-UA retry → Playwright → Firecrawl) plus
                    robots/sitemap/llms + shallow crawl

Cloudflare access strategy (no site hardcoding) — measure parameters, do not skip them:
  1. curl_cffi Chrome TLS impersonation (passive CF allow)
  2. httpx with browser UA + X-SEO-GEO-Auditor identity header
  3. Playwright JS clearance → reuse cf_clearance cookies on HTTP clients
  4. Firecrawl for critical bodies if still challenged
  - Escalation applies to the audited eTLD+1 site family (staging/www/prod)
  - Discovery prefers same-origin sitemap/robots paths before off-host declarations
  - CF 52x = origin down (not a bot block); unresolved challenges stay Not Meeting

Agents are pure consumers of the resulting PageContext plus their own API calls,
which keeps each agent small and independently testable.
"""

from __future__ import annotations  # Forward references for typing

import asyncio  # Concurrency primitives for parallel fetching
import json  # Parse JSON-LD script blocks
import re  # JSON-LD recovery from RSC / hidden HTML
import time  # Measure time-to-first-byte
import xml.etree.ElementTree as ET  # Parse sitemap XML
from dataclasses import dataclass, field  # Lightweight containers
from urllib.parse import urljoin, urlparse  # Resolve relative links + decompose URLs

import httpx  # Async HTTP client
from bs4 import BeautifulSoup  # HTML parsing

from app.clients import FirecrawlClient  # Render fallback
from app.config import Settings  # Crawl tunables


# ============================================================================
# 1. PageContext + supporting structures
# ============================================================================


@dataclass
class LinkInfo:
    """A single hyperlink discovered on the page."""

    url: str  # Absolute resolved URL
    anchor: str  # Visible anchor text (stripped)
    rel: str  # Value of the rel attribute (e.g. "nofollow")
    is_internal: bool  # True when the link stays on the same registrable host


@dataclass
class SitemapInfo:
    """Result of fetching and validating the sitemap(s)."""

    exists: bool = False  # Whether any sitemap was found
    is_index: bool = False  # Whether the sitemap is a <sitemapindex>
    url: str = ""  # The sitemap URL that was used
    url_count: int = 0  # Number of <loc> URLs discovered (index children or page locs)
    lastmod_count: int = 0  # How many entries carried a <lastmod>
    sub_sitemaps: list[str] = field(default_factory=list)  # Child sitemaps when an index
    locs: list[str] = field(default_factory=list)  # Page <loc> URLs (indexes expanded)
    page_urls: list[str] = field(default_factory=list)  # Origin-rewritten page URLs for full audit
    http_loc_count: int = 0  # HTTP locs when the site is served over HTTPS
    loc_status: dict[str, int] = field(default_factory=dict)  # loc url -> HTTP status
    blocked: bool = False  # True when bot protection blocked sitemap fetch
    block_detail: str = ""  # Evidence when blocked (e.g. status=403)


@dataclass
class PageContext:
    """All signals derived from the audited page, shared by every agent."""

    # --- Identity / network ---
    url: str  # The URL requested by the user (normalised)
    final_url: str = ""  # URL after redirects were followed
    status_code: int = 0  # Final HTTP status code
    redirect_chain: list[tuple[str, int]] = field(default_factory=list)  # (url, status) hops
    http_version: str = ""  # Negotiated protocol, e.g. "HTTP/2"
    ttfb_ms: float = 0.0  # Time-to-first-byte in milliseconds
    headers: dict[str, str] = field(default_factory=dict)  # Final response headers (lower-cased keys)
    tls_ok: bool = False  # Whether the connection used valid HTTPS

    # --- Markup ---
    raw_html: str = ""  # HTML exactly as returned by httpx (pre-JS)
    rendered_html: str = ""  # HTML after Playwright rendering (post-JS), if available
    html: str = ""  # Best available HTML (rendered if present, else raw)
    soup: BeautifulSoup | None = None  # Parsed DOM of `html`
    raw_soup: BeautifulSoup | None = None  # Parsed DOM of `raw_html` (for JS-render diffing)

    # --- Extracted text + structure ---
    title: str = ""  # <title> text
    meta_description: str = ""  # <meta name=description> content
    meta_robots: str = ""  # <meta name=robots> content
    canonical: str = ""  # <link rel=canonical> href
    lang: str = ""  # <html lang> value
    headings: dict[str, list[str]] = field(default_factory=dict)  # h1..h6 -> list of texts
    visible_text: str = ""  # Concatenated visible text of the page
    word_count: int = 0  # Number of words in `visible_text`
    paragraphs: list[str] = field(default_factory=list)  # Paragraph texts (<p>)

    # --- Links / media / data ---
    links: list[LinkInfo] = field(default_factory=list)  # All discovered links
    images: list[dict] = field(default_factory=list)  # {src, alt, has_dims, lazy}
    jsonld: list[dict] = field(default_factory=list)  # Parsed JSON-LD blocks
    meta_tags: dict[str, str] = field(default_factory=dict)  # name/property -> content

    # --- Site-level resources ---
    robots_txt: str = ""  # Contents of /robots.txt ("" if missing)
    robots_exists: bool = False  # Whether /robots.txt returned 200
    llms_txt_exists: bool = False  # Whether /llms.txt exists
    llms_full_txt_exists: bool = False  # Whether /llms-full.txt exists
    sitemap: SitemapInfo = field(default_factory=SitemapInfo)  # Sitemap discovery result

    # --- Shallow internal crawl ---
    internal_depths: dict[str, int] = field(default_factory=dict)  # url -> clicks-from-home depth
    link_status: dict[str, int] = field(default_factory=dict)  # checked url -> status code

    # --- HeuristicsAI site audit supplementary crawl signals ---
    html_byte_size: int = 0  # Raw HTML payload size in bytes
    content_encoding: str = ""  # Content-Encoding response header
    has_doctype: bool = False  # Whether raw HTML declares a DOCTYPE
    has_charset: bool = False  # Charset declared in meta or Content-Type
    has_meta_refresh: bool = False  # Meta http-equiv=refresh present
    script_urls: list[str] = field(default_factory=list)  # Absolute script src URLs
    stylesheet_urls: list[str] = field(default_factory=list)  # Absolute stylesheet href URLs
    asset_status: dict[str, int] = field(default_factory=dict)  # JS/CSS url -> status
    asset_cache: dict[str, str] = field(default_factory=dict)  # JS/CSS url -> Cache-Control
    asset_encoding: dict[str, str] = field(default_factory=dict)  # JS/CSS url -> Content-Encoding
    image_status: dict[str, int] = field(default_factory=dict)  # Image url -> status
    external_link_status: dict[str, int] = field(default_factory=dict)  # External href -> status
    malformed_links: list[str] = field(default_factory=list)  # Hrefs that failed URL validation
    crawl_failures: list[dict[str, str]] = field(default_factory=list)  # {url, reason}
    dns_ok: bool = True  # False when the primary host failed DNS resolution
    www_resolve_ok: bool = True  # www vs apex redirect consistency
    tls_version: str = ""  # Negotiated TLS version (e.g. TLSv1.3)
    tls_cert_hostname_ok: bool = True  # Certificate CN/SAN matches host
    tls_cert_days_remaining: int | None = None  # Days until certificate expiry
    robots_blocked_internal: list[str] = field(default_factory=list)  # Internal assets blocked by robots
    robots_blocked_external: list[str] = field(default_factory=list)  # External assets blocked by robots
    orphaned_sitemap_pages: list[str] = field(default_factory=list)  # Sitemap URLs with no inlinks
    tls_hosts: list[dict] = field(default_factory=list)  # Per-host TLS {host, version, cipher, weak_cipher, sni_ok}
    resource_page_links: list[dict] = field(default_factory=list)  # {url, content_type} anchor-linked resources
    crawl_page_status: dict[str, int] = field(default_factory=dict)  # shallow-crawl url -> HTTP status
    crawled_titles: dict[str, str] = field(default_factory=dict)  # shallow-crawl url -> title text
    crawled_outlinks: dict[str, list[str]] = field(default_factory=dict)  # normalized url -> internal targets
    internal_inlink_counts: dict[str, int] = field(default_factory=dict)  # normalized url -> incoming internal links
    http_homepage_https_ok: bool = True  # HTTP homepage redirects/canonicals to HTTPS
    http_homepage_detail: str = ""  # Evidence from HTTP homepage probe

    # --- PageSpeed Insights (filled by the orchestrator before agents run) ---
    psi_mobile: dict = field(default_factory=dict)  # Raw PSI response (mobile strategy)
    psi_desktop: dict = field(default_factory=dict)  # Raw PSI response (desktop strategy)

    # --- Errors collected while building the context ---
    errors: list[str] = field(default_factory=list)  # Non-fatal crawl errors

    @property
    def host(self) -> str:
        """Return the host of the final URL (e.g. "example.com")."""
        return urlparse(self.final_url or self.url).netloc.lower()  # Lower-cased network location

    @property
    def origin(self) -> str:
        """Return scheme://host for the audited page (used to build robots/sitemap URLs)."""
        parts = urlparse(self.final_url or self.url)  # Parse the effective URL
        return f"{parts.scheme}://{parts.netloc}"  # Reassemble the origin

    @property
    def internal_links(self) -> list[LinkInfo]:
        """All links that stay on the same host."""
        return [link for link in self.links if link.is_internal]  # Filter to internal links

    @property
    def outbound_links(self) -> list[LinkInfo]:
        """All links that point to a different host."""
        return [link for link in self.links if not link.is_internal]  # Filter to external links

    def header(self, name: str) -> str:
        """Case-insensitively fetch a response header value (or "")."""
        return self.headers.get(name.lower(), "")  # Headers are stored lower-cased


# ============================================================================
# 2. Parser (pure DOM -> data; no network calls)
# ============================================================================


def parse_into_context(ctx: PageContext) -> None:
    """Populate `ctx` text/structure fields from `ctx.html` in place."""
    # Choose rendered HTML when available, else the raw HTML
    html = ctx.html or ctx.rendered_html or ctx.raw_html
    soup = BeautifulSoup(html, "lxml") if html else BeautifulSoup("", "lxml")  # Parse best HTML
    ctx.soup = soup  # Store the parsed DOM for agents to query
    # Also parse the raw (pre-JS) HTML separately so the technical agent can diff JS rendering
    ctx.raw_soup = BeautifulSoup(ctx.raw_html, "lxml") if ctx.raw_html else soup

    _parse_head(ctx, soup)  # Title, meta description/robots, canonical, lang, meta tags
    _parse_headings(ctx, soup)  # h1..h6 trees
    _parse_links(ctx, soup)  # Internal/external links with anchors + rel
    _parse_images(ctx, soup)  # Image src/alt/dimensions/lazy
    _parse_assets(ctx, soup)  # Script and stylesheet URLs (reads <script src>)
    _parse_markup_flags(ctx, soup)  # DOCTYPE, charset, meta refresh
    _parse_jsonld(ctx, soup)  # JSON-LD structured data blocks (reads <script ld+json>)
    # MUST run last: _parse_text extracts <script>/<style>/<noscript>/<template>
    # from the shared soup, so any parser that reads those tags (assets, jsonld)
    # has to run before this point or it sees an empty tree.
    _parse_text(ctx, soup)  # Visible text, paragraphs, word count


def _parse_head(ctx: PageContext, soup: BeautifulSoup) -> None:
    """Extract <title>, meta description/robots, canonical, lang and all meta tags."""
    title_tag = soup.find("title")  # The document title element
    ctx.title = title_tag.get_text(strip=True) if title_tag else ""  # Title text or ""

    html_tag = soup.find("html")  # Root element carries the lang attribute
    ctx.lang = (html_tag.get("lang", "") if html_tag else "").strip()  # Page language

    # Walk every <meta> tag and index it by name or property for fast lookup
    for meta in soup.find_all("meta"):  # Iterate all meta elements
        key = (meta.get("name") or meta.get("property") or "").lower()  # Prefer name, else property
        if not key:  # Skip meta tags without a name/property (e.g. charset)
            continue  # Nothing to index
        ctx.meta_tags[key] = meta.get("content", "")  # Record the content value

    ctx.meta_description = ctx.meta_tags.get("description", "")  # Standard meta description
    ctx.meta_robots = ctx.meta_tags.get("robots", "")  # Meta robots directives

    canonical = soup.find("link", rel=lambda v: v and "canonical" in v)  # <link rel=canonical>
    ctx.canonical = urljoin(ctx.final_url, canonical.get("href", "")) if canonical else ""  # Absolute


def _parse_headings(ctx: PageContext, soup: BeautifulSoup) -> None:
    """Collect the text of each heading level into ctx.headings."""
    for level in range(1, 7):  # Heading levels h1 through h6
        tag = f"h{level}"  # Build the tag name
        # Store the stripped text of every heading at this level
        ctx.headings[tag] = [h.get_text(strip=True) for h in soup.find_all(tag)]


def _parse_text(ctx: PageContext, soup: BeautifulSoup) -> None:
    """Extract visible text, paragraph list and word count."""
    # Remove non-content elements so they do not pollute the visible text
    for bad in soup(["script", "style", "noscript", "template"]):  # Iterate noise elements
        bad.extract()  # Drop them from the tree

    ctx.paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]  # Paragraph texts
    ctx.visible_text = soup.get_text(" ", strip=True)  # All remaining visible text
    ctx.word_count = len(ctx.visible_text.split())  # Word count via whitespace split


def _parse_links(ctx: PageContext, soup: BeautifulSoup) -> None:
    """Resolve all anchors to absolute URLs and classify internal vs external."""
    page_host = registrable_host(urlparse(ctx.final_url or ctx.url).netloc)  # www == apex
    for a in soup.find_all("a", href=True):  # Iterate anchors that have an href
        href = a["href"].strip()  # Raw href value
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):  # Skip non-navigational
            continue  # Ignore script/mail/phone/in-page anchors
        absolute = urljoin(ctx.final_url or ctx.url, href)  # Resolve relative to the page URL
        if not _is_valid_http_url(absolute):
            ctx.malformed_links.append(href)
            continue
        link_host = urlparse(absolute).netloc.lower()  # Host of the target
        rel = " ".join(a.get("rel", [])) if a.get("rel") else ""  # rel attribute as a string
        same_site = link_host == "" or registrable_host(link_host) == page_host
        ctx.links.append(  # Record the structured link
            LinkInfo(
                url=absolute,  # Absolute target URL
                anchor=a.get_text(strip=True),  # Visible anchor text
                rel=rel,  # rel value (e.g. nofollow)
                is_internal=same_site,  # Same registrable host => internal
            )
        )


def _parse_images(ctx: PageContext, soup: BeautifulSoup) -> None:
    """Record each image's src, alt, explicit dimensions and lazy-loading flag."""
    base = ctx.final_url or ctx.url
    for img in soup.find_all("img"):  # Iterate image elements
        src = img.get("src", "")
        absolute = urljoin(base, src) if src else ""
        ctx.images.append(  # Record structured image data
            {
                "src": src,  # Raw src attribute
                "absolute": absolute,  # Resolved absolute URL
                "alt": img.get("alt"),  # alt attribute (None when absent, "" when decorative)
                "has_dims": bool(img.get("width") and img.get("height")),  # Explicit width+height
                "lazy": img.get("loading", "") == "lazy",  # Native lazy loading enabled
            }
        )


def _parse_assets(ctx: PageContext, soup: BeautifulSoup) -> None:
    """Collect absolute script and stylesheet URLs referenced by the page."""
    base = ctx.final_url or ctx.url
    for script in soup.find_all("script", src=True):
        ctx.script_urls.append(urljoin(base, script["src"].strip()))
    for link in soup.find_all("link", href=True):
        rel = " ".join(link.get("rel", [])) if link.get("rel") else ""
        if "stylesheet" in rel.lower():
            ctx.stylesheet_urls.append(urljoin(base, link["href"].strip()))


def _parse_markup_flags(ctx: PageContext, soup: BeautifulSoup) -> None:
    """Detect DOCTYPE, charset and meta refresh from markup and headers."""
    raw = (ctx.raw_html or ctx.html or "").lstrip()
    ctx.has_doctype = raw.lower().startswith("<!doctype")
    charset_header = ctx.header("content-type")
    ctx.has_charset = bool(
        soup.find("meta", charset=True)
        or soup.find("meta", attrs={"http-equiv": lambda v: v and v.lower() == "content-type"})
        or "charset=" in charset_header.lower()
    )
    refresh = soup.find("meta", attrs={"http-equiv": lambda v: v and v.lower() == "refresh"})
    ctx.has_meta_refresh = refresh is not None and bool(refresh.get("content"))


def _ingest_jsonld(ctx: PageContext, data) -> None:
    """Add a parsed JSON-LD value (object, list, or @graph) to the page context."""
    if isinstance(data, list):
        ctx.jsonld.extend(d for d in data if isinstance(d, dict))
    elif isinstance(data, dict) and "@graph" in data:
        graph = data.get("@graph")
        if isinstance(graph, list):
            ctx.jsonld.extend(d for d in graph if isinstance(d, dict))
        elif isinstance(graph, dict):
            ctx.jsonld.append(graph)
        rest = {k: v for k, v in data.items() if k != "@graph"}
        if rest.get("@type"):
            ctx.jsonld.append(rest)
    elif isinstance(data, dict):
        ctx.jsonld.append(data)


def _coerce_jsonld(text: str):
    """Parse JSON-LD text, tolerating comments and HTML-escaped quotes."""
    raw = (text or "").strip()
    if not raw:
        return None
    raw = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
    raw = raw.replace("&quot;", '"').replace("&#34;", '"').replace("&amp;", "&")
    for candidate in (raw, raw[raw.find("{") : raw.rfind("}") + 1] if "{" in raw else ""):
        if not candidate:
            continue
        try:
            return json.loads(candidate)
        except Exception:
            continue
    return None


def _extract_schema_objects(html: str) -> list:
    """Pull schema.org JSON objects out of raw HTML (RSC / hidden streams)."""
    found: list = []
    for match in re.finditer(r'"@context"\s*:\s*"https?://schema\.org"', html or "", re.I):
        start = html.rfind("{", 0, match.start())
        if start < 0:
            continue
        depth = 0
        for idx in range(start, len(html)):
            char = html[idx]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    data = _coerce_jsonld(html[start : idx + 1])
                    if isinstance(data, (dict, list)):
                        found.append(data)
                    break
    return found


def _parse_jsonld(ctx: PageContext, soup: BeautifulSoup) -> None:
    """Parse JSON-LD from script tags and Next.js/RSC hidden markup."""
    scripts = soup.find_all("script", type=lambda t: t and "ld+json" in str(t).lower())
    for script in scripts:
        data = _coerce_jsonld(script.string or script.get_text() or "")
        if data is not None:
            _ingest_jsonld(ctx, data)
    if ctx.jsonld:
        return
    raw = ctx.html or ctx.raw_html or ""
    for m in re.finditer(
        r"<script[^>]*type=['\"][^'\"]*ld\+json[^'\"]*['\"][^>]*>(.*?)</script>",
        raw,
        re.I | re.S,
    ):
        data = _coerce_jsonld(m.group(1))
        if data is not None:
            _ingest_jsonld(ctx, data)
    if ctx.jsonld:
        return
    for data in _extract_schema_objects(raw):
        _ingest_jsonld(ctx, data)


# ============================================================================
# 3. Fetcher (all page I/O)
# ============================================================================


def registrable_host(netloc: str) -> str:
    """Return a host key that treats www and non-www as the same site."""
    return netloc.lower().removeprefix("www.")


def _is_valid_http_url(url: str) -> bool:
    """Return True when `url` looks like a fetchable http(s) URL."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.netloc or " " in url:
        return False
    return True


def normalize_crawl_url(url: str) -> str:
    """Normalize a crawl URL for depth/inlink graph keys (scheme + host + path)."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return f"{parsed.scheme}://{host}{path}"


def extract_internal_link_urls(html: str, base_url: str) -> list[str]:
    """Parse internal hyperlink targets from an HTML snippet."""
    page_host = registrable_host(urlparse(base_url).netloc)
    soup = BeautifulSoup(html, "lxml")
    out: list[str] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        absolute = urljoin(base_url, href)
        if not _is_valid_http_url(absolute):
            continue
        link_host = urlparse(absolute).netloc.lower()
        if link_host and registrable_host(link_host) != page_host:
            continue
        norm = normalize_crawl_url(absolute)
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


_RESOURCE_LINK_EXTENSIONS = (
    ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".ico",
    ".mp4", ".webm", ".mp3", ".wav", ".zip", ".rar", ".7z",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv",
)

_WEAK_CIPHER_MARKERS = ("RC4", "DES", "3DES", "NULL", "EXPORT", "ANON", "MD5")


def _discover_site_hosts(ctx: PageContext) -> list[str]:
    """Return unique HTTPS hostnames under the same registrable domain (cap 15)."""
    apex = registrable_host(ctx.host)
    hosts: set[str] = set()
    primary = urlparse(ctx.final_url or ctx.url).netloc.lower()
    if primary:
        hosts.add(primary)
    for url in ctx.sitemap.locs + [link.url for link in ctx.links] + [ctx.canonical]:
        if not url:
            continue
        host = urlparse(url).netloc.lower()
        if host and registrable_host(host) == apex:
            hosts.add(host)
    return sorted(hosts)[:15]


def _cert_hostnames(cert: dict) -> set[str]:
    """Extract lower-cased hostnames from a peer certificate dict."""
    names: set[str] = set()
    for _key, value in cert.get("subjectAltName", []):
        if _key == "DNS" and value:
            names.add(value.lower().removeprefix("www."))
    for rdns in cert.get("subject", ()):
        for key, value in rdns:
            if key == "commonName" and value:
                names.add(value.lower().removeprefix("www."))
    return names


def _cert_matches_host(cert: dict, hostname: str) -> bool:
    """Return True when the certificate covers `hostname`."""
    host = hostname.lower().removeprefix("www.")
    names = _cert_hostnames(cert)
    if host in names:
        return True
    return any(name.startswith("*.") and host.endswith(name[2:]) for name in names)


def _cert_subject_key(cert: dict) -> tuple:
    """Fingerprint certificate identity for comparison."""
    sans = tuple(sorted(_cert_hostnames(cert)))
    cn = ""
    for rdns in cert.get("subject", ()):
        for key, value in rdns:
            if key == "commonName":
                cn = value
    return (cn, sans)


def _is_weak_tls(version: str, cipher_name: str) -> bool:
    """Flag deprecated TLS versions and weak cipher suites."""
    if version in ("TLSv1", "TLSv1.1"):
        return True
    upper = cipher_name.upper()
    return any(marker in upper for marker in _WEAK_CIPHER_MARKERS)


def _tls_inspect_host(hostname: str) -> dict:
    """Blocking TLS probe: version, cipher strength, cert match, SNI behaviour."""
    import datetime
    import socket
    import ssl

    result: dict = {
        "host": hostname,
        "version": "",
        "cipher": "",
        "weak_cipher": False,
        "hostname_ok": False,
        "sni_ok": True,
        "days_remaining": None,
    }
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((hostname, 443), timeout=8) as raw:
            with ctx.wrap_socket(raw, server_hostname=hostname) as ss:
                result["version"] = ss.version() or ""
                cipher = ss.cipher()
                if cipher:
                    result["cipher"] = cipher[0]
                    result["weak_cipher"] = _is_weak_tls(result["version"], cipher[0])
                with_cert = ss.getpeercert() or {}
                result["hostname_ok"] = _cert_matches_host(with_cert, hostname)
                not_after = with_cert.get("notAfter")
                if not_after:
                    expiry = datetime.datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z")
                    result["days_remaining"] = (expiry - datetime.datetime.utcnow()).days

        without_cert: dict = {}
        try:
            ctx_no_verify = ssl.create_default_context()
            ctx_no_verify.check_hostname = False
            ctx_no_verify.verify_mode = ssl.CERT_NONE
            ip = socket.gethostbyname(hostname)
            with socket.create_connection((ip, 443), timeout=8) as raw:
                with ctx_no_verify.wrap_socket(raw) as ss:
                    without_cert = ss.getpeercert() or {}
        except Exception:
            without_cert = {}

        with_match = _cert_matches_host(with_cert, hostname)
        without_match = _cert_matches_host(without_cert, hostname) if without_cert else False
        if with_match:
            result["sni_ok"] = True
        elif without_cert and _cert_subject_key(with_cert) == _cert_subject_key(without_cert):
            result["sni_ok"] = False
        else:
            result["sni_ok"] = without_match
    except Exception as exc:
        result["error"] = str(exc)
        result["sni_ok"] = False
    return result


def registrable_host(netloc: str) -> str:
    """Return a host key that treats www and non-www as the same host label."""
    return netloc.lower().split("@")[-1].split(":")[0].removeprefix("www.")


# Multi-part public suffixes (generic — not brand/site specific).
_MULTIPART_SECOND_LEVEL = frozenset({"co", "com", "net", "org", "gov", "ac", "edu", "ltd", "plc"})


def site_family(netloc: str) -> str:
    """Approx eTLD+1 so staging/www/prod share one escalation scope (no site hardcoding)."""
    host = registrable_host(netloc)
    parts = [p for p in host.split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    # example.co.uk / example.com.au
    if len(parts) >= 3 and parts[-2] in _MULTIPART_SECOND_LEVEL and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def normalise_url(url: str) -> str:
    """Ensure the URL has a scheme so httpx and urljoin behave predictably."""
    url = url.strip()  # Trim incidental whitespace
    if not url.startswith(("http://", "https://")):  # Missing scheme
        url = "https://" + url  # Default to HTTPS
    return url  # Normalised URL


# Browser-compatible UA used for Cloudflare escalation (custom bot UAs are often challenged).
_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_BROWSER_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"

# Strong JS/WAF challenge markers only (avoid CSP strings / generic "access denied" copy).
_CF_CHALLENGE_MARKERS = (
    "just a moment",
    "cf-browser-verification",
    "challenge-platform",
    "cdn-cgi/challenge",
    "checking your browser",
    "enable javascript and cookies to continue",
    "cf-chl-",
    "cf-chl/",
    "error code 1020",
    "error code 1015",
    "sorry, you have been blocked",
    "blocked by security policy",
    "attention required! | cloudflare",
)

# Soft-block statuses often returned by Cloudflare/WAF instead of a real page error.
# (503 is only treated as a bot block when CF challenge headers/body are present.)
_BOT_SOFT_BLOCK_STATUSES = frozenset({401, 403, 429})

# Cloudflare 52x = origin/infrastructure failure (not a JS/bot challenge).
# These pages often still include "Cloudflare Ray ID" in the HTML body.
_CF_ORIGIN_ERROR_STATUSES = frozenset(range(520, 528))

# Sentinel status: URL could not be verified because of bot protection (not a site 4xx/5xx).
STATUS_BOT_BLOCKED = -403

# Fetch classification — single source of truth for CF/WAF handling.
FETCH_OK = "ok"
FETCH_BOT_CHALLENGE = "bot_challenge"
FETCH_ORIGIN_ERROR = "origin_error"
FETCH_HTTP_ERROR = "http_error"
FETCH_TRANSPORT_ERROR = "transport_error"


def is_http_error_status(status: int) -> bool:
    """True for real HTTP client/server errors (excludes bot-block sentinel)."""
    return status >= 400


def is_bot_blocked_status(status: int) -> bool:
    """True when status is the bot-protection sentinel."""
    return status == STATUS_BOT_BLOCKED


def is_reportable_http_error(status: int) -> bool:
    """True for real broken-page statuses (excludes bot sentinel and WAF soft-blocks)."""
    return is_http_error_status(status) and status not in _BOT_SOFT_BLOCK_STATUSES


@dataclass
class FetchResult:
    """Normalised response from httpx, Playwright, or Firecrawl."""

    status_code: int = 0
    text: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    final_url: str = ""
    http_version: str = ""
    content: bytes = b""
    history: list[tuple[str, int]] = field(default_factory=list)
    blocked: bool = False
    via: str = "httpx"
    fetch_class: str = FETCH_OK


def _is_challenge_body(text: str) -> bool:
    """Return True when body looks like a Cloudflare/bot interstitial."""
    if not text:
        return False
    lower = text[:8000].lower()
    if any(marker in lower for marker in _CF_CHALLENGE_MARKERS):
        return True
    # Ray ID alone is not enough (origin-error pages include it); need challenge chrome.
    if "cloudflare ray id" in lower and (
        "cf-browser-verification" in lower
        or "challenge-platform" in lower
        or "cdn-cgi/challenge" in lower
        or "just a moment" in lower
        or "attention required" in lower
    ):
        return True
    return False


def _is_cloudflare_origin_error(status_code: int, text: str = "") -> bool:
    """True for Cloudflare 52x origin failures (timeout, SSL, unreachable, etc.)."""
    if status_code in _CF_ORIGIN_ERROR_STATUSES:
        return True
    # Bare/edge bodies like "error code: 522" (status sometimes missing from intermediaries).
    sample = (text or "")[:2000].lower()
    return "error code" in sample and any(f"52{i}" in sample for i in range(8))


def _has_cloudflare_headers(headers: dict[str, str] | None) -> bool:
    headers = headers or {}
    server = headers.get("server", "").lower()
    return (
        "cf-ray" in headers
        or "cf-cache-status" in headers
        or "cloudflare" in server
        or server == "cloudflare"
    )


def classify_fetch(
    status_code: int,
    text: str = "",
    headers: dict[str, str] | None = None,
    *,
    blocked: bool = False,
) -> str:
    """Classify a response for crawl/reporting (single CF strategy entry point)."""
    headers = headers or {}
    if blocked and not status_code and not text:
        return FETCH_TRANSPORT_ERROR
    if _is_cloudflare_origin_error(status_code, text):
        return FETCH_ORIGIN_ERROR
    if blocked or _is_challenge_body(text):
        return FETCH_BOT_CHALLENGE
    if status_code in (*_BOT_SOFT_BLOCK_STATUSES, 503) and _has_cloudflare_headers(headers):
        return FETCH_BOT_CHALLENGE
    # Empty/short deny bodies are typical of edge blocks without an HTML challenge page.
    if status_code in _BOT_SOFT_BLOCK_STATUSES and len((text or "").strip()) < 64:
        return FETCH_BOT_CHALLENGE
    if not status_code:
        return FETCH_TRANSPORT_ERROR
    if status_code >= 400:
        return FETCH_HTTP_ERROR
    return FETCH_OK


def _is_challenge_response(status_code: int, text: str, headers: dict[str, str] | None = None) -> bool:
    """Return True when status/body/headers indicate bot protection."""
    return classify_fetch(status_code, text, headers) == FETCH_BOT_CHALLENGE


def _needs_escalation(result: FetchResult) -> bool:
    """True when the fetch ladder should try the next transport."""
    kind = result.fetch_class or classify_fetch(
        result.status_code, result.text, result.headers, blocked=result.blocked
    )
    return kind in {FETCH_BOT_CHALLENGE, FETCH_TRANSPORT_ERROR} or (
        result.status_code in _BOT_SOFT_BLOCK_STATUSES
    )


def _is_bot_blocked_fetch(result: FetchResult) -> bool:
    """True when the final fetch result is a bot/WAF challenge (not origin/HTTP errors)."""
    kind = result.fetch_class or classify_fetch(
        result.status_code, result.text, result.headers, blocked=result.blocked
    )
    return kind == FETCH_BOT_CHALLENGE or (result.blocked and kind != FETCH_ORIGIN_ERROR)


def _origin_probe_status(
    status_code: int,
    text: str = "",
    headers: dict[str, str] | None = None,
    *,
    blocked: bool = False,
) -> int:
    """Normalize an audited-origin probe status for reporting.

    Bot challenges become STATUS_BOT_BLOCKED only when there is actual evidence
    of bot protection (a CF/WAF challenge body or headers, or the caller's own
    fetch-layer evidence via `blocked=True`) so public-site audits do not treat
    Cloudflare/WAF blocks as real broken pages.
    A soft-block status with no such evidence is a real page error (e.g. a
    genuinely auth-gated or rate-limited page) and passes through unchanged.
    Real 404/410, CF 52x origin errors, and non-CF 5xx always pass through.
    """
    kind = classify_fetch(status_code, text, headers, blocked=blocked)
    if kind == FETCH_BOT_CHALLENGE:
        return STATUS_BOT_BLOCKED
    if kind == FETCH_ORIGIN_ERROR:
        return status_code or 0
    return status_code or 0


def _looks_like_sitemap(text: str) -> bool:
    """Return True when text appears to be sitemap XML."""
    sample = text.lstrip()[:2000].lower()
    return "<urlset" in sample or "<sitemapindex" in sample


def _same_origin_sitemap_fallback(declared: str, origin: str) -> str:
    """Map an off-host Sitemap: URL onto the audited origin path (no site hardcoding)."""
    if not declared or not origin:
        return ""
    declared_path = urlparse(declared).path or "/sitemap.xml"
    if not declared_path.startswith("/"):
        declared_path = "/" + declared_path
    return urljoin(origin.rstrip("/") + "/", declared_path.lstrip("/"))


class Fetcher:
    """Builds a PageContext for a single target URL."""

    def __init__(self, http: httpx.AsyncClient, settings: Settings, firecrawl: FirecrawlClient) -> None:
        """Store the HTTP client, settings and render fallback."""
        self._http = http  # Shared async HTTP client
        self._settings = settings  # Crawl tunables
        self._firecrawl = firecrawl  # Firecrawl render fallback
        self._audited_host = ""  # Registrable host for the audit target
        self._site_family = ""  # eTLD+1 family (staging/www/prod share escalation)
        self._pw = None  # Playwright driver (lazy)
        self._browser = None  # Chromium browser (lazy)
        self._context = None  # Browser context with clearance cookies
        self._pw_lock = asyncio.Lock()  # Serialize session creation / navigations
        self._pw_ready = False  # True after session bootstrap finished
        self._pw_cleared = False  # True when CF challenge was cleared once
        self._pw_skip = False  # True when Playwright cannot beat bot protection
        self._curl = None  # Shared curl_cffi session (Chrome TLS + cookie jar)
        self._clearance_cookies: list[dict] = []  # cf_clearance etc. from Playwright

    async def fetch(self, url: str) -> PageContext:
        """Fetch everything and return a populated PageContext."""
        normalised = normalise_url(url)
        ctx = PageContext(url=normalised)
        host = urlparse(normalised).netloc
        self._audited_host = registrable_host(host)
        self._site_family = site_family(host)
        try:
            await self._ensure_curl_session()
            await self._fetch_main(ctx)
            # robots before sitemap so Sitemap: directive is available
            await self._fetch_robots(ctx)
            await asyncio.gather(
                self._render(ctx),
                self._fetch_llms(ctx),
                self._fetch_sitemap(ctx),
                return_exceptions=True,
            )
            ctx.html = ctx.rendered_html or ctx.raw_html
            if classify_fetch(ctx.status_code, ctx.html, ctx.headers) == FETCH_BOT_CHALLENGE:
                ctx.errors.append("page HTML still looks like a bot-protection challenge")
            parse_into_context(ctx)
            await self._internal_crawl(ctx)
            await self._supplementary_probes(ctx)
            return ctx
        finally:
            await self._close_playwright()
            await self._close_curl_session()

    def _is_audited_url(self, url: str) -> bool:
        """True when URL belongs to the audited registrable host (or host unset)."""
        if not self._audited_host:
            return True
        host = registrable_host(urlparse(url).netloc)
        return not host or host == self._audited_host

    def _is_site_family_url(self, url: str) -> bool:
        """True when URL is in the audited site family (eTLD+1), for CF escalation."""
        if not self._site_family:
            return True
        host = urlparse(url).netloc
        if not host:
            return True
        return site_family(host) == self._site_family

    def _browser_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """Browser-like headers used across the Cloudflare access ladder."""
        headers = {
            "User-Agent": _BROWSER_UA,
            "Accept": _BROWSER_ACCEPT,
            "Accept-Language": "en-US,en;q=0.9",
            "Upgrade-Insecure-Requests": "1",
            "X-SEO-GEO-Auditor": "1.0",
        }
        if extra:
            headers.update(extra)
        headers["User-Agent"] = _BROWSER_UA
        return headers

    def _origin_home(self, url: str) -> str:
        """Homepage URL for the host — CF JS challenges clear more reliably here."""
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return url
        return f"{parsed.scheme}://{parsed.netloc}/"

    async def _ensure_curl_session(self) -> bool:
        """Create a shared curl_cffi session with Chrome TLS impersonation."""
        if self._curl is not None:
            return True
        if not self._settings.enable_curl_cffi:
            return False
        try:
            from curl_cffi.requests import AsyncSession

            self._curl = AsyncSession(
                impersonate=self._settings.curl_cffi_impersonate or "chrome",
                timeout=self._settings.crawl_timeout_seconds,
                allow_redirects=True,
                headers=self._browser_headers(),
            )
            return True
        except Exception:
            self._curl = None
            return False

    async def _close_curl_session(self) -> None:
        """Close the shared curl_cffi session."""
        curl = self._curl
        self._curl = None
        if curl is None:
            return
        try:
            await curl.close()
        except Exception:
            pass

    async def _apply_clearance_cookies(self, cookies: list[dict]) -> None:
        """Reuse Playwright/CF clearance cookies on httpx + curl_cffi for later probes."""
        if not cookies:
            return
        self._clearance_cookies = cookies
        for cookie in cookies:
            name = cookie.get("name")
            value = cookie.get("value")
            if not name:
                continue
            domain = (cookie.get("domain") or "").lstrip(".") or None
            path = cookie.get("path") or "/"
            try:
                self._http.cookies.set(name, value, domain=domain, path=path)
            except Exception:
                try:
                    self._http.cookies.set(name, value)
                except Exception:
                    pass
        if self._curl is not None:
            try:
                for cookie in cookies:
                    name = cookie.get("name")
                    value = cookie.get("value")
                    if not name:
                        continue
                    self._curl.cookies.set(
                        name,
                        value,
                        domain=cookie.get("domain") or "",
                        path=cookie.get("path") or "/",
                    )
            except Exception:
                pass

    async def _sync_playwright_cookies(self) -> None:
        """Copy Playwright jar (incl. cf_clearance) into HTTP clients."""
        if self._context is None:
            return
        try:
            cookies = await self._context.cookies()
        except Exception:
            return
        await self._apply_clearance_cookies(cookies)

    async def _get(
        self,
        url: str,
        *,
        allow_firecrawl: bool = True,
        headers: dict[str, str] | None = None,
    ) -> FetchResult:
        """GET by obtaining Cloudflare access, then measuring the URL.

        Ladder for site-family URLs (goal: succeed, not ignore blocks):
          1) curl_cffi Chrome TLS impersonation (passive CF allow)
          2) httpx with browser UA + any clearance cookies
          3) Playwright JS clearance → sync cf_clearance → retry HTTP
          4) Playwright direct body
          5) Firecrawl render (critical bodies)

        Off-family URLs are not escalated. CF 52x origin errors pass through
        (Cloudflare is up; the origin behind it is not).
        """
        if not self._is_site_family_url(url):
            return await self._httpx_get(url, headers=headers)

        browser_headers = self._browser_headers(headers)
        result = FetchResult(blocked=True, via="httpx", fetch_class=FETCH_TRANSPORT_ERROR)

        # Step 1: Chrome TLS impersonation — CF often allows this where plain httpx fails.
        if self._settings.enable_curl_cffi:
            await self._ensure_curl_session()
            curl_result = await self._curl_get(url, headers=browser_headers)
            if not _needs_escalation(curl_result):
                return curl_result
            if curl_result.status_code or curl_result.text:
                result = curl_result

        # Step 2: httpx (may already carry cf_clearance from a prior Playwright clear).
        httpx_result = await self._httpx_get(url, headers=browser_headers)
        if not _needs_escalation(httpx_result):
            httpx_result.via = "httpx-browser" if httpx_result.via == "httpx" else httpx_result.via
            return httpx_result
        if httpx_result.status_code or httpx_result.text:
            result = httpx_result

        # Step 3: Clear JS challenge in Chromium, reuse cookies, retry HTTP.
        if self._settings.enable_playwright and not self._pw_skip:
            cleared = await self._ensure_playwright_session(url)
            if cleared and self._pw_cleared:
                await self._sync_playwright_cookies()
                if self._settings.enable_curl_cffi:
                    retry = await self._curl_get(url, headers=browser_headers)
                    if not _needs_escalation(retry):
                        retry.via = "curl_cffi+clearance"
                        return retry
                    if retry.status_code or retry.text:
                        result = retry
                retry = await self._httpx_get(url, headers=browser_headers)
                if not _needs_escalation(retry):
                    retry.via = "httpx+clearance"
                    return retry
                if retry.status_code or retry.text:
                    result = retry

            pw = await self._playwright_get(url, allow_navigate=True)
            if not _needs_escalation(pw) and (pw.status_code or pw.text):
                await self._sync_playwright_cookies()
                return pw
            if pw.status_code or pw.text:
                result = pw

        # Step 4: Firecrawl as last resort for measurable body content.
        if allow_firecrawl and self._firecrawl.enabled:
            fc = await self._firecrawl_get(url)
            if not _needs_escalation(fc) and fc.text:
                return fc

        if _needs_escalation(result) or _is_bot_blocked_fetch(result):
            result.blocked = True
            result.fetch_class = FETCH_BOT_CHALLENGE
        return result

    async def _curl_get(self, url: str, headers: dict[str, str] | None = None) -> FetchResult:
        """GET via curl_cffi with Chrome TLS/JA3 impersonation."""
        if not await self._ensure_curl_session() or self._curl is None:
            return FetchResult(blocked=True, via="curl_cffi", fetch_class=FETCH_TRANSPORT_ERROR)
        try:
            response = await self._curl.get(url, headers=headers or self._browser_headers())
            text = response.text or ""
            hdrs = {str(k).lower(): str(v) for k, v in dict(response.headers).items()}
            kind = classify_fetch(response.status_code, text, hdrs)
            # Do not feed CF challenge/origin-error HTML into SEO parsers as page content.
            usable = kind == FETCH_OK or kind == FETCH_HTTP_ERROR
            final = str(getattr(response, "url", "") or url)
            raw_ver = getattr(response, "http_version", None)
            if raw_ver in (1, "1", "1.1", "HTTP/1.1"):
                http_version = "HTTP/1.1"
            elif raw_ver in (2, "2", "2.0", "h2", "HTTP/2"):
                http_version = "HTTP/2"
            elif raw_ver in (3, "3", "h3", "HTTP/3"):
                http_version = "HTTP/3"
            else:
                http_version = str(raw_ver or "")
            return FetchResult(
                status_code=int(response.status_code or 0),
                text=text if usable else "",
                headers=hdrs,
                final_url=final,
                http_version=http_version,
                content=text.encode("utf-8", errors="ignore") if usable else b"",
                history=[(final, int(response.status_code or 0))],
                blocked=kind == FETCH_BOT_CHALLENGE,
                via="curl_cffi",
                fetch_class=kind,
            )
        except Exception:
            return FetchResult(blocked=True, via="curl_cffi", fetch_class=FETCH_TRANSPORT_ERROR)

    async def _httpx_get(self, url: str, headers: dict[str, str] | None = None) -> FetchResult:
        """Plain httpx GET; classifies Cloudflare challenges vs origin errors."""
        try:
            response = await self._http.get(url, headers=headers or {})
            text = response.text
            hdrs = {k.lower(): v for k, v in response.headers.items()}
            kind = classify_fetch(response.status_code, text, hdrs)
            usable = kind == FETCH_OK or kind == FETCH_HTTP_ERROR
            history = [(str(hop.url), hop.status_code) for hop in response.history]
            history.append((str(response.url), response.status_code))
            return FetchResult(
                status_code=response.status_code,
                text=text if usable else "",
                headers=hdrs,
                final_url=str(response.url),
                http_version=response.http_version,
                content=response.content if usable else b"",
                history=history,
                blocked=kind == FETCH_BOT_CHALLENGE,
                via="httpx",
                fetch_class=kind,
            )
        except Exception:
            # Treat transport failure as escalate-worthy for site-family hosts.
            return FetchResult(
                status_code=0,
                blocked=True,
                via="httpx",
                fetch_class=FETCH_TRANSPORT_ERROR,
            )

    async def _firecrawl_get(self, url: str) -> FetchResult:
        """Fetch body via Firecrawl scrape (rawHtml preferred)."""
        text = await self._firecrawl.fetch_body(url)
        if not text:
            return FetchResult(blocked=True, via="firecrawl", fetch_class=FETCH_TRANSPORT_ERROR)
        kind = classify_fetch(200, text, {})
        if kind == FETCH_BOT_CHALLENGE:
            return FetchResult(blocked=True, via="firecrawl", fetch_class=kind)
        return FetchResult(
            status_code=200,
            text=text,
            final_url=url,
            content=text.encode("utf-8", errors="ignore"),
            via="firecrawl",
            fetch_class=kind,
        )

    async def _ensure_playwright_session(self, seed_url: str) -> bool:
        """Launch Chromium, clear CF JS challenge on the origin home, sync cookies."""
        if self._pw_skip:
            return False
        if self._pw_ready and self._context is not None:
            return True
        if not self._settings.enable_playwright:
            return False
        async with self._pw_lock:
            if self._pw_skip:
                return False
            if self._pw_ready and self._context is not None:
                return True
            try:
                from playwright.async_api import async_playwright

                clearance_url = self._origin_home(seed_url)
                self._pw = await async_playwright().start()
                self._browser = await self._pw.chromium.launch(
                    headless=True,
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--disable-dev-shm-usage",
                        "--no-sandbox",
                    ],
                )
                self._context = await self._browser.new_context(
                    user_agent=_BROWSER_UA,
                    viewport={"width": 1365, "height": 900},
                    locale="en-US",
                    ignore_https_errors=True,
                    extra_http_headers={
                        "Accept-Language": "en-US,en;q=0.9",
                        "X-SEO-GEO-Auditor": "1.0",
                    },
                )
                await self._context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
                page = await self._context.new_page()
                try:
                    await page.goto(clearance_url, wait_until="domcontentloaded", timeout=45000)
                    cleared = False
                    # CF managed challenges often resolve within a few seconds in a real browser.
                    for _ in range(20):
                        content = await page.content()
                        if classify_fetch(200, content, {}) != FETCH_BOT_CHALLENGE:
                            cleared = True
                            break
                        await page.wait_for_timeout(1000)
                    self._pw_cleared = cleared
                    if cleared:
                        await self._apply_clearance_cookies(await self._context.cookies())
                    else:
                        # Keep context for one navigated fetch attempt; mark skip only after that fails.
                        self._pw_cleared = False
                finally:
                    await page.close()
                self._pw_ready = self._context is not None
                return self._pw_ready
            except Exception:
                self._pw_skip = True
                await self._close_playwright()
                return False

    async def _close_playwright(self) -> None:
        """Release Playwright resources for this audit."""
        context, browser, pw = self._context, self._browser, self._pw
        self._context = self._browser = self._pw = None
        self._pw_ready = False
        for obj, method in ((context, "close"), (browser, "close"), (pw, "stop")):
            if obj is None:
                continue
            try:
                await getattr(obj, method)()
            except Exception:
                pass

    async def _playwright_request(self, url: str) -> FetchResult:
        """Lightweight GET via Playwright request API (no page navigation)."""
        if self._pw_skip or not await self._ensure_playwright_session(url):
            return FetchResult(blocked=True, via="playwright", fetch_class=FETCH_BOT_CHALLENGE)
        assert self._context is not None
        try:
            resp = await self._context.request.get(url, timeout=15000)
            text = await resp.text()
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            kind = classify_fetch(resp.status, text, hdrs)
            blocked = kind == FETCH_BOT_CHALLENGE
            return FetchResult(
                status_code=resp.status,
                text="" if blocked else text,
                headers=hdrs,
                final_url=resp.url,
                content=b"" if blocked else text.encode("utf-8", errors="ignore"),
                blocked=blocked,
                via="playwright",
                fetch_class=kind,
            )
        except Exception:
            return FetchResult(blocked=True, via="playwright", fetch_class=FETCH_TRANSPORT_ERROR)

    async def _playwright_get(self, url: str, *, allow_navigate: bool = True) -> FetchResult:
        """GET via shared Playwright context (request API, optional single navigation)."""
        result = await self._playwright_request(url)
        if not _needs_escalation(result) and result.status_code:
            return result
        if not allow_navigate or self._pw_skip or self._context is None:
            return result

        async with self._pw_lock:
            if self._pw_skip or self._context is None:
                return FetchResult(blocked=True, via="playwright", fetch_class=FETCH_BOT_CHALLENGE)
            page = await self._context.new_page()
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                status = resp.status if resp else 0
                text = ""
                if resp is not None:
                    try:
                        text = await resp.text()
                    except Exception:
                        text = await page.content()
                else:
                    text = await page.content()

                for _ in range(6):
                    if classify_fetch(status or 403, text, {}) != FETCH_BOT_CHALLENGE:
                        break
                    await page.wait_for_timeout(750)
                    text = await page.content()
                    status = 200

                kind = classify_fetch(status or 403, text, {})
                if kind == FETCH_BOT_CHALLENGE:
                    self._pw_skip = True
                    return FetchResult(
                        status_code=status or 403,
                        text="",
                        final_url=page.url,
                        blocked=True,
                        via="playwright",
                        fetch_class=kind,
                    )
                self._pw_cleared = True
                await self._apply_clearance_cookies(await self._context.cookies())
                return FetchResult(
                    status_code=status or 200,
                    text=text,
                    final_url=page.url,
                    content=text.encode("utf-8", errors="ignore"),
                    via="playwright",
                    fetch_class=kind,
                )
            except Exception:
                return FetchResult(blocked=True, via="playwright", fetch_class=FETCH_TRANSPORT_ERROR)
            finally:
                await page.close()

    async def _fetch_main(self, ctx: PageContext) -> None:
        """GET the target URL, recording status, redirects, headers, protocol and TTFB."""
        start = time.perf_counter()
        try:
            result = await self._get(ctx.url, allow_firecrawl=True)
            ctx.ttfb_ms = (time.perf_counter() - start) * 1000.0
            ctx.status_code = result.status_code or (403 if result.blocked else 0)
            ctx.final_url = result.final_url or ctx.url
            ctx.http_version = result.http_version or ctx.http_version
            ctx.raw_html = result.text
            ctx.html_byte_size = len(result.content) if result.content else len(result.text.encode("utf-8", errors="ignore"))
            ctx.content_encoding = result.headers.get("content-encoding", "")
            ctx.headers = result.headers
            ctx.tls_ok = ctx.final_url.startswith("https://")
            ctx.redirect_chain = list(result.history) or [(ctx.final_url, ctx.status_code)]
            if _is_bot_blocked_fetch(result):
                ctx.errors.append(f"main fetch blocked by bot protection (via={result.via})")
            elif result.via not in ("httpx",):
                ctx.errors.append(f"main fetch used bypass via={result.via}")
            # Keep audited host / site family in sync after redirects
            final_host = urlparse(ctx.final_url).netloc
            self._audited_host = registrable_host(final_host) or self._audited_host
            self._site_family = site_family(final_host) or self._site_family
        except Exception as exc:
            ctx.errors.append(f"main fetch failed: {exc}")
            ctx.final_url = ctx.url
            msg = str(exc).lower()
            if "getaddrinfo" in msg or "name or service not known" in msg or "nodename nor servname" in msg:
                ctx.dns_ok = False

    async def _render(self, ctx: PageContext) -> None:
        """Render the page with Playwright; fall back to Firecrawl; else leave empty."""
        url = ctx.final_url or ctx.url
        if self._settings.enable_playwright:
            html = await self._render_via_session(url)
            if not html:
                html = await self._render_playwright(url)
            if html and not _is_challenge_body(html):
                ctx.rendered_html = html
                return
        if self._firecrawl.enabled:
            html = await self._firecrawl.rendered_html(url)
            if html and not _is_challenge_body(html):
                ctx.rendered_html = html

    async def _render_via_session(self, url: str) -> str:
        """Render using the shared bypass browser context when available."""
        if self._pw_skip or not await self._ensure_playwright_session(url):
            return ""
        assert self._context is not None
        async with self._pw_lock:
            if self._pw_skip or self._context is None:
                return ""
            page = await self._context.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                html = await page.content()
                if _is_challenge_body(html):
                    self._pw_skip = True
                    return ""
                return html
            except Exception:
                return ""
            finally:
                await page.close()

    async def _render_playwright(self, url: str) -> str:
        """Use a one-off headless Chromium to obtain post-JS HTML ("" on failure)."""
        try:
            from playwright.async_api import async_playwright

            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True)
                try:
                    page = await browser.new_page(user_agent=_BROWSER_UA)
                    await page.goto(url, wait_until="networkidle", timeout=30000)
                    html = await page.content()
                    return "" if _is_challenge_body(html) else html
                finally:
                    await browser.close()
        except Exception:
            return ""

    async def _fetch_robots(self, ctx: PageContext) -> None:
        """Fetch /robots.txt and record its contents + existence."""
        robots_url = urljoin(ctx.origin + "/", "robots.txt")
        try:
            result = await self._get(robots_url, allow_firecrawl=True)
            if _is_bot_blocked_fetch(result):
                ctx.robots_exists = False
                ctx.robots_txt = ""
                ctx.errors.append(f"robots.txt blocked by bot protection (via={result.via})")
                return
            if (result.fetch_class or "") == FETCH_ORIGIN_ERROR:
                ctx.robots_exists = False
                ctx.robots_txt = ""
                ctx.errors.append(
                    f"robots.txt origin error status={result.status_code} via={result.via}"
                )
                return
            ctx.robots_exists = result.status_code == 200 and bool(result.text.strip())
            ctx.robots_txt = result.text if ctx.robots_exists else ""
        except Exception:
            ctx.robots_exists = False

    async def _fetch_llms(self, ctx: PageContext) -> None:
        """Probe for /llms.txt and /llms-full.txt (existence only)."""
        llms_url = urljoin(ctx.origin + "/", "llms.txt")
        llms_full_url = urljoin(ctx.origin + "/", "llms-full.txt")
        llms_status, llms_full_status = await asyncio.gather(
            self._status(llms_url),
            self._status(llms_full_url),
        )
        ctx.llms_txt_exists = llms_status == 200
        ctx.llms_full_txt_exists = llms_full_status == 200

    async def _fetch_sitemap(self, ctx: PageContext) -> None:
        """Locate sitemap, follow indexes, and collect origin-rewritten page URLs.

        Strategy (generic, no site hardcoding):
          1. Robots `Sitemap:` on the audited origin (or same-origin path mirror)
          2. `{origin}/sitemap.xml` and common aliases
          3. Off-host robots Sitemap: in the same site family (fallback)
          4. Expand `<sitemapindex>` children into page `<loc>` lists
          5. Rewrite same-family locs onto the audited origin for full-page audits
        """
        default_url = urljoin(ctx.origin + "/", "sitemap.xml")
        declared = self._sitemap_url_from_robots(ctx)
        same_origin_declared = ""
        if declared:
            if self._is_audited_url(declared):
                same_origin_declared = declared
            else:
                same_origin_declared = _same_origin_sitemap_fallback(declared, ctx.origin)

        candidates: list[str] = []
        for url in (
            same_origin_declared,
            default_url,
            urljoin(ctx.origin + "/", "sitemap_index.xml"),
            urljoin(ctx.origin + "/", "wp-sitemap.xml"),
            declared,
        ):
            if url and url not in candidates:
                candidates.append(url)

        last_blocked_detail = ""
        saw_bot_block = False
        last_failure = ""
        chosen_url = candidates[0] if candidates else default_url

        for sitemap_url in candidates:
            chosen_url = sitemap_url
            try:
                result = await self._get(sitemap_url, allow_firecrawl=True)
            except Exception as exc:
                last_failure = f"error={type(exc).__name__} url={sitemap_url}"
                continue

            kind = result.fetch_class or classify_fetch(
                result.status_code, result.text, result.headers, blocked=result.blocked
            )
            if kind == FETCH_ORIGIN_ERROR:
                last_failure = f"status={result.status_code} via={result.via} url={sitemap_url}"
                ctx.errors.append(f"sitemap origin error: {last_failure}")
                continue

            if _is_bot_blocked_fetch(result):
                saw_bot_block = True
                last_blocked_detail = (
                    f"bot_protection status={result.status_code or 403} via={result.via}"
                )
                ctx.errors.append(f"sitemap blocked: {last_blocked_detail} url={sitemap_url}")
                continue

            if result.status_code == 200 and result.text.strip():
                info = SitemapInfo(url=sitemap_url)
                if _looks_like_sitemap(result.text) or not _is_challenge_body(result.text):
                    info.exists = True
                    self._parse_sitemap_xml(result.text, info)
                    if info.url_count == 0 and not _looks_like_sitemap(result.text):
                        info.exists = False
                        last_failure = f"not_xml status=200 via={result.via} url={sitemap_url}"
                        continue
                    await self._expand_sitemap_pages(ctx, info)
                    ctx.sitemap = info
                    return

            if result.status_code:
                last_failure = f"status={result.status_code} via={result.via} url={sitemap_url}"
                ctx.errors.append(f"sitemap fetch failed: {last_failure}")

        info = SitemapInfo(url=chosen_url)
        if saw_bot_block:
            info.blocked = True
            info.block_detail = last_blocked_detail or last_failure or "bot_protection"
        elif last_failure:
            info.block_detail = last_failure
        ctx.sitemap = info

    def _sitemap_url_from_robots(self, ctx: PageContext) -> str:
        """Return the first Sitemap: directive in robots.txt, if any."""
        for line in ctx.robots_txt.splitlines():  # Scan robots.txt lines
            if line.lower().startswith("sitemap:"):  # Sitemap directive
                return line.split(":", 1)[1].strip()  # Return the URL after the colon
        return ""  # No directive found

    def _rewrite_loc_to_origin(self, loc: str, origin: str) -> str:
        """Map a same-family sitemap loc onto the audited origin (staging vs prod)."""
        if not loc or not origin:
            return loc
        if not self._is_site_family_url(loc):
            return loc
        parsed = urlparse(loc)
        origin_parsed = urlparse(origin)
        path = parsed.path or "/"
        query = f"?{parsed.query}" if parsed.query else ""
        return f"{origin_parsed.scheme}://{origin_parsed.netloc}{path}{query}"

    def _parse_sitemap_xml(self, xml_text: str, info: SitemapInfo) -> None:
        """Populate counts and index detection from sitemap XML text."""
        try:  # Sitemaps are sometimes invalid XML
            root = ET.fromstring(xml_text.encode("utf-8"))  # Parse the XML tree
        except Exception:  # Invalid XML
            return  # Leave counts at zero
        # Strip XML namespaces so tag matching is simple
        tag = root.tag.split("}")[-1]  # Local name of the root element
        info.is_index = tag == "sitemapindex"  # <sitemapindex> => index of sub-sitemaps
        for loc in root.iter():  # Walk every element
            local = loc.tag.split("}")[-1]  # Local element name
            if local == "loc" and loc.text:  # A <loc> URL entry
                loc_url = loc.text.strip()
                info.url_count += 1  # Count the URL
                if info.is_index:  # Sub-sitemap URLs inside an index
                    info.sub_sitemaps.append(loc_url)  # Record the child sitemap
                elif len(info.locs) < 5000:  # Page URLs (raised cap for full-site coverage)
                    info.locs.append(loc_url)
            elif local == "lastmod" and loc.text:  # A <lastmod> entry
                info.lastmod_count += 1  # Count populated lastmod values

    async def _expand_sitemap_pages(self, ctx: PageContext, info: SitemapInfo) -> None:
        """Follow sitemap indexes and build origin-rewritten page URL list."""
        max_pages = max(1, int(self._settings.sitemap_audit_max_pages))
        page_locs: list[str] = []
        if info.is_index and info.sub_sitemaps:
            seen_sitemaps: set[str] = set()
            queue = list(dict.fromkeys(info.sub_sitemaps))
            while queue and len(page_locs) < max_pages:
                child_url = queue.pop(0)
                if child_url in seen_sitemaps:
                    continue
                seen_sitemaps.add(child_url)
                # Prefer same-origin child when robots listed production hosts.
                fetch_url = self._rewrite_loc_to_origin(child_url, ctx.origin)
                try:
                    result = await self._get(fetch_url, allow_firecrawl=True)
                except Exception:
                    continue
                if _is_bot_blocked_fetch(result) or not result.text:
                    continue
                if not _looks_like_sitemap(result.text):
                    continue
                child = SitemapInfo(url=fetch_url)
                self._parse_sitemap_xml(result.text, child)
                if child.is_index:
                    for nested in child.sub_sitemaps:
                        if nested not in seen_sitemaps:
                            queue.append(nested)
                    continue
                for loc in child.locs:
                    if len(page_locs) >= max_pages:
                        break
                    page_locs.append(loc)
            info.locs = page_locs
            info.url_count = len(page_locs)
        elif not info.is_index:
            page_locs = list(info.locs)

        rewritten: list[str] = []
        seen_pages: set[str] = set()
        for loc in page_locs:
            audit_url = normalize_crawl_url(self._rewrite_loc_to_origin(loc, ctx.origin))
            if not audit_url or audit_url in seen_pages:
                continue
            if not self._is_site_family_url(audit_url):
                continue
            # Skip non-page sitemap artifacts (images/video sitemaps still yield http URLs).
            path = urlparse(audit_url).path.lower()
            if path.endswith((".xml", ".xsl", ".css", ".js", ".jpg", ".jpeg", ".png", ".gif", ".webp")):
                continue
            seen_pages.add(audit_url)
            rewritten.append(audit_url)
            if len(rewritten) >= max_pages:
                break
        info.page_urls = rewritten
        if rewritten:
            info.locs = rewritten

    async def fetch_page_only(self, url: str, *, seed: PageContext | None = None) -> PageContext:
        """Fetch + parse one page for sitemap coverage audits (no site-wide re-crawl).

        Reuses robots/sitemap from `seed` when provided so child pages inherit site
        discovery context without re-fetching robots/sitemap for every URL.
        """
        normalised = normalise_url(url)
        ctx = PageContext(url=normalised)
        host = urlparse(normalised).netloc
        self._audited_host = registrable_host(host) or self._audited_host
        self._site_family = site_family(host) or self._site_family
        await self._fetch_main(ctx)
        # Prefer raw HTML; render only when the body is empty/challenged.
        if not ctx.raw_html or len(ctx.raw_html) < 400 or _is_challenge_body(ctx.raw_html):
            await self._render(ctx)
        ctx.html = ctx.rendered_html or ctx.raw_html
        if seed is not None:
            ctx.robots_exists = seed.robots_exists
            ctx.robots_txt = seed.robots_txt
            ctx.sitemap = seed.sitemap
            ctx.llms_txt_exists = seed.llms_txt_exists
            ctx.llms_full_txt_exists = seed.llms_full_txt_exists
        parse_into_context(ctx)
        return ctx

    async def _internal_crawl(self, ctx: PageContext) -> None:
        """Breadth-first crawl (depth<=3) over internal links + sitemap seeds.

        Fetches each visited page, records click-depth, outgoing links, titles,
        and aggregates incoming internal link counts for the site audit PDF.
        Sitemap `page_urls` are seeded so coverage is not limited to nav links.
        """
        max_pages = self._settings.crawl_max_internal_pages
        home = normalize_crawl_url(ctx.final_url or ctx.url)
        page_host = registrable_host(urlparse(home).netloc)

        ctx.internal_depths[home] = 0
        ctx.crawl_page_status[home] = ctx.status_code or 0
        if ctx.title:
            ctx.crawled_titles[home] = ctx.title

        home_outlinks = list(
            dict.fromkeys(normalize_crawl_url(link.url) for link in ctx.internal_links)
        )
        # Seed sitemap pages so blog/orphan URLs are crawled even if not in nav HTML.
        sitemap_seeds = [
            normalize_crawl_url(u)
            for u in (ctx.sitemap.page_urls or ctx.sitemap.locs)
            if u and registrable_host(urlparse(u).netloc) == page_host
        ]
        for seed in sitemap_seeds:
            if seed != home and seed not in home_outlinks:
                home_outlinks.append(seed)
        ctx.crawled_outlinks[home] = home_outlinks

        sample = home_outlinks[:max_pages]
        statuses = await asyncio.gather(*(self._status(u) for u in sample))
        ctx.link_status = dict(zip(sample, statuses))
        for url, status in ctx.link_status.items():
            if status == STATUS_BOT_BLOCKED or status in _BOT_SOFT_BLOCK_STATUSES:
                # Bot protection blocked verification — not a real site 4xx/5xx.
                continue
            if status == 0:
                ctx.crawl_failures.append({"url": url, "reason": "unreachable"})
            elif is_reportable_http_error(status):
                ctx.crawl_failures.append({"url": url, "reason": f"http_{status}"})

        frontier: list[tuple[str, int]] = [(url, 1) for url in home_outlinks]
        seen = {home}

        while frontier and len(ctx.internal_depths) < max_pages:
            current, depth = frontier.pop(0)
            current = normalize_crawl_url(current)
            if current in seen or depth > 3:
                continue
            if registrable_host(urlparse(current).netloc) != page_host:
                continue
            seen.add(current)
            ctx.internal_depths[current] = depth

            if current == home:
                outlinks = ctx.crawled_outlinks.get(home, [])
            else:
                status, html = await self._fetch_crawl_snippet(current)
                ctx.crawl_page_status[current] = status
                if (
                    status == STATUS_BOT_BLOCKED
                    or status == 0
                    or status >= 400
                    or not html
                ):
                    ctx.crawled_outlinks[current] = []
                    continue
                soup = BeautifulSoup(html, "lxml")
                title_tag = soup.find("title")
                title = (title_tag.string or "").strip() if title_tag and title_tag.string else ""
                if title:
                    ctx.crawled_titles[current] = title
                outlinks = extract_internal_link_urls(html, current)
                ctx.crawled_outlinks[current] = outlinks

            for link in outlinks:
                norm = normalize_crawl_url(link)
                if registrable_host(urlparse(norm).netloc) != page_host:
                    continue
                if norm not in seen and depth < 3:
                    frontier.append((norm, depth + 1))

        inlinks: dict[str, int] = {}
        for targets in ctx.crawled_outlinks.values():
            for target in targets:
                norm = normalize_crawl_url(target)
                if registrable_host(urlparse(norm).netloc) == page_host:
                    inlinks[norm] = inlinks.get(norm, 0) + 1
        ctx.internal_inlink_counts = inlinks

    async def _fetch_crawl_snippet(self, url: str) -> tuple[int, str]:
        """Fetch HTML for shallow-crawl link/title parsing (with CF bypass on site family).

        Firecrawl is not used here — it would spray paid scrapes across the BFS.
        Critical resources (main/robots/sitemap) already escalate to Firecrawl in `_get`.
        """
        try:
            if self._is_site_family_url(url):
                result = await self._get(url, allow_firecrawl=False)
                status = _origin_probe_status(
                    result.status_code,
                    result.text,
                    result.headers,
                    blocked=result.blocked,
                )
                if status == STATUS_BOT_BLOCKED or status == 0:
                    return status, ""
                if status >= 400 or not result.text:
                    return status, ""
                return status or 200, result.text[:16384]
            response = await self._http.get(url, headers={"Range": "bytes=0-16384"})
            return response.status_code, response.text if response.status_code < 400 else ""
        except Exception:
            return 0, ""

    async def _httpx_status_with_headers(
        self, url: str, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, str], str]:
        """HEAD/GET via httpx; returns status, headers, and a short body sample."""
        try:
            response = await self._http.head(url, headers=headers or {})
            text = ""
            hdrs = {k.lower(): v for k, v in response.headers.items()}
            if response.status_code >= 400 or classify_fetch(response.status_code, "", hdrs) in {
                FETCH_BOT_CHALLENGE,
                FETCH_TRANSPORT_ERROR,
            }:
                response = await self._http.get(
                    url, headers={**(headers or {}), "Range": "bytes=0-2048"}
                )
                text = response.text
                hdrs = {k.lower(): v for k, v in response.headers.items()}
            return response.status_code, hdrs, text
        except Exception:
            return 0, {}, ""

    async def _status(self, url: str) -> int:
        """Return the HTTP status code for a URL (0 on failure), preferring HEAD."""
        status, _headers = await self._status_with_headers(url)
        return status

    async def _status_with_headers(self, url: str) -> tuple[int, dict[str, str]]:
        """Return status for a URL using the same Cloudflare access ladder as `_get`.

        Goal is a real measurable status. Only if every access path fails do we
        return STATUS_BOT_BLOCKED (so WAF challenges are not mis-scored as site 4xx).
        CF 52x origin errors pass through as real infrastructure failures.
        """
        if not self._is_site_family_url(url):
            status, headers, _text = await self._httpx_status_with_headers(url)
            return status, headers

        browser_headers = self._browser_headers()

        # Prefer curl_cffi (Chrome TLS) — often enough for CF to allow the probe.
        if self._settings.enable_curl_cffi:
            curl_result = await self._curl_get(url, headers=browser_headers)
            kind = curl_result.fetch_class or classify_fetch(
                curl_result.status_code, curl_result.text, curl_result.headers, blocked=curl_result.blocked
            )
            if kind == FETCH_ORIGIN_ERROR:
                return curl_result.status_code or 0, curl_result.headers
            if kind not in {FETCH_BOT_CHALLENGE, FETCH_TRANSPORT_ERROR} and curl_result.status_code not in _BOT_SOFT_BLOCK_STATUSES:
                return curl_result.status_code or 0, curl_result.headers

        status, headers, text = await self._httpx_status_with_headers(url, headers=browser_headers)
        kind = classify_fetch(status, text, headers)
        if kind == FETCH_ORIGIN_ERROR:
            return status, headers
        if kind not in {FETCH_BOT_CHALLENGE, FETCH_TRANSPORT_ERROR} and status not in _BOT_SOFT_BLOCK_STATUSES:
            return status, headers

        # Obtain clearance, then re-probe with cookies.
        if self._settings.enable_playwright and not self._pw_skip:
            if await self._ensure_playwright_session(url):
                await self._sync_playwright_cookies()
                if self._settings.enable_curl_cffi:
                    retry = await self._curl_get(url, headers=browser_headers)
                    rkind = retry.fetch_class or classify_fetch(
                        retry.status_code, retry.text, retry.headers, blocked=retry.blocked
                    )
                    if rkind not in {FETCH_BOT_CHALLENGE, FETCH_TRANSPORT_ERROR} and retry.status_code not in _BOT_SOFT_BLOCK_STATUSES:
                        return retry.status_code or 0, retry.headers
                status2, headers2, text2 = await self._httpx_status_with_headers(url, headers=browser_headers)
                kind2 = classify_fetch(status2, text2, headers2)
                if kind2 not in {FETCH_BOT_CHALLENGE, FETCH_TRANSPORT_ERROR} and status2 not in _BOT_SOFT_BLOCK_STATUSES:
                    return status2, headers2
                if status2:
                    status, headers, text, kind = status2, headers2, text2, kind2

            result = await self._playwright_request(url)
            normalized = _origin_probe_status(
                result.status_code,
                result.text,
                result.headers or headers,
                blocked=result.blocked,
            )
            if normalized == STATUS_BOT_BLOCKED:
                return STATUS_BOT_BLOCKED, result.headers or headers
            if normalized and normalized not in _BOT_SOFT_BLOCK_STATUSES:
                return normalized, result.headers or headers

        return (
            _origin_probe_status(status, text, headers, blocked=kind == FETCH_BOT_CHALLENGE),
            headers,
        )

    async def _supplementary_probes(self, ctx: PageContext) -> None:
        """Run asset, TLS, WWW, sitemap and robots cross-checks for site audit params."""
        await asyncio.gather(
            self._probe_assets(ctx),
            self._probe_external_links(ctx),
            self._probe_www(ctx),
            self._probe_http_homepage(ctx),
            self._probe_crawl_titles(ctx),
            self._probe_tls(ctx),
            self._validate_sitemap_urls(ctx),
            self._check_robots_resources(ctx),
            self._detect_orphaned_sitemap_pages(ctx),
            self._probe_resource_page_links(ctx),
            return_exceptions=True,
        )
        if ctx.final_url.startswith("https://") and ctx.sitemap.locs:
            ctx.sitemap.http_loc_count = sum(1 for loc in ctx.sitemap.locs if loc.startswith("http://"))

    async def _probe_assets(self, ctx: PageContext) -> None:
        """HEAD-check images and JS/CSS assets referenced by the audited page."""
        page_host = registrable_host(urlparse(ctx.final_url or ctx.url).netloc)
        asset_urls = list(dict.fromkeys(ctx.script_urls + ctx.stylesheet_urls))[:40]
        image_urls = [
            img.get("absolute", "")
            for img in ctx.images
            if img.get("absolute") and _is_valid_http_url(img.get("absolute", ""))
        ][:40]

        async def check_asset(url: str) -> None:
            status, headers = await self._status_with_headers(url)
            ctx.asset_status[url] = status
            ctx.asset_cache[url] = headers.get("cache-control", "")
            ctx.asset_encoding[url] = headers.get("content-encoding", "")

        async def check_image(url: str) -> None:
            ctx.image_status[url] = await self._status(url)

        await asyncio.gather(*(check_asset(u) for u in asset_urls), return_exceptions=True)
        await asyncio.gather(*(check_image(u) for u in image_urls), return_exceptions=True)

        for url, status in ctx.asset_status.items():
            host = registrable_host(urlparse(url).netloc)
            if host == page_host and is_reportable_http_error(status):
                ctx.crawl_failures.append({"url": url, "reason": f"asset_http_{status}"})

    async def _probe_external_links(self, ctx: PageContext) -> None:
        """Sample external href targets for broken links and 403 responses."""
        sample = list(dict.fromkeys(l.url for l in ctx.outbound_links))[:25]
        statuses = await asyncio.gather(*(self._status(u) for u in sample))
        ctx.external_link_status = dict(zip(sample, statuses))

    async def _probe_http_homepage(self, ctx: PageContext) -> None:
        """Verify the HTTP homepage redirects or canonicals to HTTPS."""
        parsed = urlparse(ctx.final_url or ctx.url)
        host = parsed.hostname or ""
        if not host or parsed.scheme != "https":
            return
        http_url = f"http://{host}/"
        try:
            result = await self._get(http_url, allow_firecrawl=True)
            final = result.final_url or http_url
            if final.startswith("https://"):
                ctx.http_homepage_https_ok = True
                ctx.http_homepage_detail = f"redirects to {final}"
                return
            html = result.text[:8000] if (result.status_code or 0) < 400 else ""
            canonical = ""
            if html and not _is_challenge_body(html):
                soup = BeautifulSoup(html, "lxml")
                tag = soup.find("link", rel=lambda v: v and "canonical" in v.lower())
                if tag and tag.get("href"):
                    canonical = urljoin(final, tag["href"])
            if canonical.startswith("https://"):
                ctx.http_homepage_https_ok = True
                ctx.http_homepage_detail = f"canonical={canonical}"
            else:
                ctx.http_homepage_https_ok = False
                detail = f"final={final}, canonical={canonical or 'missing'}"
                if result.blocked:
                    detail += "; bot_protection"
                ctx.http_homepage_detail = detail
        except Exception as exc:
            ctx.http_homepage_https_ok = False
            ctx.http_homepage_detail = f"fetch failed: {exc}"

    async def _probe_crawl_titles(self, ctx: PageContext) -> None:
        """Backfill titles for crawled URLs missed during BFS."""
        missing = [u for u in ctx.internal_depths if u not in ctx.crawled_titles][:50]

        async def fetch_title(url: str) -> None:
            status, html = await self._fetch_crawl_snippet(url)
            if status == STATUS_BOT_BLOCKED or status == 0 or status >= 400 or not html:
                return
            soup = BeautifulSoup(html, "lxml")
            title_tag = soup.find("title")
            title = (title_tag.string or "").strip() if title_tag and title_tag.string else ""
            if title:
                ctx.crawled_titles[url] = title

        await asyncio.gather(*(fetch_title(u) for u in missing), return_exceptions=True)

    async def _probe_www(self, ctx: PageContext) -> None:
        """Compare www vs non-www homepage resolution."""
        parsed = urlparse(ctx.final_url or ctx.url)
        host = parsed.netloc.lower()
        if not host:
            return
        if host.startswith("www."):
            alt_host = host.removeprefix("www.")
        else:
            alt_host = f"www.{host}"
        alt_url = f"{parsed.scheme}://{alt_host}/"
        try:
            result = await self._get(alt_url, allow_firecrawl=True)
            final_host = urlparse(result.final_url or alt_url).netloc.lower()
            ctx.www_resolve_ok = registrable_host(final_host) == registrable_host(host)
        except Exception:
            ctx.www_resolve_ok = False

    async def _probe_tls(self, ctx: PageContext) -> None:
        """Inspect TLS version, cipher, cert and SNI for discovered site hosts."""
        parsed = urlparse(ctx.final_url or ctx.url)
        if not ctx.tls_ok and parsed.scheme != "https":
            return
        hosts = _discover_site_hosts(ctx)
        if not hosts:
            return
        loop = asyncio.get_running_loop()
        probes = await asyncio.gather(
            *[loop.run_in_executor(None, _tls_inspect_host, host) for host in hosts],
            return_exceptions=True,
        )
        for probe in probes:
            if isinstance(probe, dict):
                ctx.tls_hosts.append(probe)

        primary = (parsed.hostname or "").lower()
        primary_row = next((row for row in ctx.tls_hosts if row.get("host", "").lower() == primary), None)
        if primary_row is None and ctx.tls_hosts:
            primary_row = ctx.tls_hosts[0]
        if primary_row:
            ctx.tls_version = primary_row.get("version", "")
            ctx.tls_cert_hostname_ok = primary_row.get("hostname_ok", True)
            ctx.tls_cert_days_remaining = primary_row.get("days_remaining")

    async def _probe_resource_page_links(self, ctx: PageContext) -> None:
        """Flag non-HTML resources linked via anchor tags instead of media elements."""
        if not ctx.soup:
            return
        base = ctx.final_url or ctx.url
        candidates: list[str] = []
        for anchor in ctx.soup.find_all("a", href=True):
            if anchor.get("download") is not None:
                continue
            href = anchor["href"].strip()
            absolute = urljoin(base, href)
            if not _is_valid_http_url(absolute):
                continue
            path = urlparse(absolute).path.lower()
            if any(path.endswith(ext) for ext in _RESOURCE_LINK_EXTENSIONS):
                candidates.append(absolute)

        for url in list(dict.fromkeys(candidates))[:20]:
            status, headers = await self._status_with_headers(url)
            if status >= 400:
                continue
            content_type = headers.get("content-type", "").split(";")[0].strip().lower()
            if not content_type or content_type in ("text/html", "application/xhtml+xml"):
                continue
            if content_type.startswith(
                ("image/", "video/", "audio/", "application/pdf", "application/zip", "application/octet-stream")
            ) or content_type in (
                "application/msword",
                "application/vnd.ms-excel",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ):
                ctx.resource_page_links.append({"url": url, "content_type": content_type})

    async def _validate_sitemap_urls(self, ctx: PageContext) -> None:
        """HEAD-check a sample of sitemap loc URLs."""
        sample = ctx.sitemap.locs[:30]
        if not sample:
            return
        statuses = await asyncio.gather(*(self._status(u) for u in sample))
        ctx.sitemap.loc_status = dict(zip(sample, statuses))

    def _robots_disallow_prefixes(self, robots_txt: str) -> list[str]:
        """Return Disallow path prefixes from robots.txt (User-agent: * block)."""
        prefixes: list[str] = []
        in_star = False
        for line in robots_txt.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            lower = line.lower()
            if lower.startswith("user-agent:"):
                agent = line.split(":", 1)[1].strip()
                in_star = agent == "*"
            elif in_star and lower.startswith("disallow:"):
                path = line.split(":", 1)[1].strip()
                if path:
                    prefixes.append(path)
        return prefixes

    async def _check_robots_resources(self, ctx: PageContext) -> None:
        """Flag JS/CSS/image URLs that robots.txt Disallow rules would block."""
        if not ctx.robots_txt:
            return
        prefixes = self._robots_disallow_prefixes(ctx.robots_txt)
        if not prefixes:
            return
        page_host = registrable_host(urlparse(ctx.final_url or ctx.url).netloc)
        resources = list(dict.fromkeys(ctx.script_urls + ctx.stylesheet_urls))[:40]
        resources += [
            img.get("absolute", "")
            for img in ctx.images
            if img.get("absolute")
        ][:40]
        for url in resources:
            if not _is_valid_http_url(url):
                continue
            path = urlparse(url).path or "/"
            if not any(path.startswith(prefix) for prefix in prefixes):
                continue
            host = registrable_host(urlparse(url).netloc)
            if host == page_host:
                ctx.robots_blocked_internal.append(url)
            else:
                ctx.robots_blocked_external.append(url)

    async def _detect_orphaned_sitemap_pages(self, ctx: PageContext) -> None:
        """Mark sitemap URLs that lack internal inlinks in the shallow crawl graph."""
        if not ctx.sitemap.locs:
            return
        reachable = set(ctx.internal_depths.keys())
        home_variants = {ctx.url, ctx.final_url, ctx.url.rstrip("/"), (ctx.final_url or "").rstrip("/")}
        for loc in ctx.sitemap.locs[:100]:
            normalised = loc.rstrip("/")
            if loc in reachable or normalised in reachable or loc in home_variants:
                continue
            if registrable_host(urlparse(loc).netloc) != registrable_host(ctx.host):
                continue
            ctx.orphaned_sitemap_pages.append(loc)
