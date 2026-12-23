import re
import html as _html
import hashlib
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit

# ── India location filter ─────────────────────────────────────────────────────

_INDIA_KEYWORDS = {
    'india', 'bengaluru', 'bangalore', 'hyderabad', 'mumbai', 'pune',
    'chennai', 'delhi', 'new delhi', 'gurugram', 'gurgaon', 'noida',
    'kolkata', 'ahmedabad',
}
# Letter boundaries, not substrings: "india" is a prefix of Indiana,
# Indianapolis, Indian Land (SC) and EEO "American Indian", all of which leaked
# US jobs into the India feed. City names only need a leading boundary — none
# is a prefix of a foreign place, and it keeps source typos like "Bengalurur".
# Lookarounds rather than \b so "IN_Bangalore" still matches.
_INDIA_RE = re.compile(
    r'(?<![a-z])india(?![a-z])|(?<![a-z])(?:'
    + '|'.join(sorted((re.escape(k) for k in _INDIA_KEYWORDS - {'india'}), key=len, reverse=True))
    + ')'
)
# US state codes / patterns that produce false positives
_EXCLUDE_PATTERNS = [
    r'indiana[,\s]+(?:usa|united states|us\b|in\b)',
    r'\bin\b[,\s]+(?:usa|united states)',
]

def is_india(location: str) -> bool:
    if not location:
        return False
    loc = location.lower()
    for pat in _EXCLUDE_PATTERNS:
        if re.search(pat, loc):
            return False
    return bool(_INDIA_RE.search(loc))


# Jobs2Web commonly uses ", IN" as the India country code. Keep this stricter
# than a plain word-boundary match so Indiana/US locations do not leak in.
_IN_COUNTRY_TOKEN_RE = re.compile(r"(?:,\s*IN(?:\s*,|\s*$)|\bIndia\b)", re.IGNORECASE)


def is_india_listing_place(text: str) -> bool:
    """Accept SAP Jobs2Web India tokens while avoiding Indiana/US false positives."""
    s = (text or "").strip()
    if not s:
        return False
    if s.upper() == "IN":
        return True
    tokens = [tok.strip(" ,") for tok in s.split()]
    if tokens and all(tok.upper() == "IN" for tok in tokens):
        return True
    return bool(is_india(s) or _IN_COUNTRY_TOKEN_RE.search(s))


# ── HTML stripping ────────────────────────────────────────────────────────────

class _Stripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self._parts = []

    def handle_data(self, data):
        self._parts.append(data)

    def get_text(self):
        return re.sub(r'\s+', ' ', ' '.join(self._parts)).strip()


def strip_html(html: str) -> str:
    if not html:
        return ''
    # Greenhouse (and some others) entity-encode their HTML
    # (&lt;p&gt; …). Unescape first so the parser sees real tags.
    unescaped = _html.unescape(html)
    s = _Stripper()
    s.feed(unescaped)
    # Without close(), text ending in "R&D" or "C&I" stays buffered as a
    # possible unfinished entity and the whole string comes back empty.
    s.close()
    return s.get_text()


# ── Stable job ID ─────────────────────────────────────────────────────────────

def _stable_url_key(url: str) -> str:
    """Scheme+host+path of a URL, lowercased host, no query/fragment/trailing
    slash — the part that identifies a posting and does NOT change between
    scrapes. Tracking/session query params (``?utm=…``, ``?source=…``, expiring
    tokens) vary run-to-run; hashing the raw URL therefore minted a NEW job_id
    for the SAME live job on every scrape, so it was never re-observed
    (``last_seen`` stuck at ``first_seen``) and the delisting loop reaped live
    jobs. Normalising here makes the fallback id deterministic across scrapes.
    A URL with no query (already stable, e.g. a clean req-id path) is unchanged,
    so this only fixes the volatile ones. Non-URL/empty input passes through."""
    if not url:
        return url or ""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    if not parts.scheme and not parts.netloc:
        return url.strip()  # not a URL (a bare slug) — leave as-is
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, "", ""))


def job_hash(title: str, url: str) -> str:
    return hashlib.md5(f"{title}|{_stable_url_key(url)}".encode()).hexdigest()[:16]


# Requisition-id tail on a Workday externalPath / apply URL, e.g. "…_R01165624".
_REQ_TAIL = re.compile(r'_([A-Za-z]{1,5}\d{4,})$')


def workday_host(tenant: str, instance: str) -> str:
    """The host a Workday tenant answers on.

    Usually `<tenant>.<pod>.myworkdayjobs.com`. NXP moved to an address with no
    pod in November 2026 and the old one answers 422 to everything, so its jobs
    went unread for six weeks. KNOWN_PORTALS writes that pod as `none`.
    """
    pod = "" if instance.strip().lower() == "none" else f".{instance.strip()}"
    return f"{tenant}{pod}.myworkdayjobs.com"


def workday_req_id(posting: dict, external_path: str) -> str | None:
    """Company requisition id for a Workday CXS posting.

    The CXS list endpoint does not return a ``jobReqId`` field; the real
    requisition id lives in ``bulletFields[0]`` and at the ``_R…`` tail of the
    posting's ``externalPath``. Precedence: bulletFields[0] -> path tail -> None.
    """
    bf = posting.get('bulletFields') or []
    if bf and isinstance(bf[0], str) and bf[0].strip():
        return bf[0].strip()
    m = _REQ_TAIL.search(external_path or '')
    return m.group(1) if m else None


# ── Company → folder name ─────────────────────────────────────────────────────

def company_slug(name: str) -> str:
    """'Goldman Sachs (alt)' → 'Goldman_Sachs'"""
    cleaned = re.sub(r'[^\w\s]', '', name).strip()
    return re.sub(r'\s+', '_', cleaned)
