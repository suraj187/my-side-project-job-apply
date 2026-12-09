"""Heuristics for remote / US detection and hard filtering."""

from __future__ import annotations

import re

from .models import Job

# US states + common US location markers.
_US_STATES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "ohio", "oklahoma", "oregon",
    "pennsylvania", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "wisconsin", "wyoming",
}
_US_STATE_ABBR = {
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id",
    "il", "in", "ia", "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms",
    "mo", "mt", "ne", "nv", "nh", "nj", "nm", "ny", "nc", "nd", "oh", "ok",
    "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt", "va", "wa", "wv",
    "wi", "wy", "dc",
}
_US_MARKERS = ("united states", "usa", "u.s.", "u.s", "us only", "us-based",
               "us based", "remote us", "remote, us", "anywhere in the us")
_GLOBAL_MARKERS = ("worldwide", "anywhere", "global", "remote - global")
_REMOTE_MARKERS = ("remote", "work from home", "wfh", "distributed")
_HYBRID_MARKERS = ("hybrid",)


def _norm(text: str) -> str:
    return (text or "").lower()


def detect_workplace(job: Job) -> str:
    """Return 'remote' | 'hybrid' | 'onsite' | '' best-effort."""
    if job.workplace in ("remote", "hybrid", "onsite"):
        return job.workplace
    blob = " ".join([_norm(job.location), _norm(job.title), _norm(job.description[:600])])
    if any(m in blob for m in _HYBRID_MARKERS):
        return "hybrid"
    if any(m in blob for m in _REMOTE_MARKERS):
        return "remote"
    return ""


def is_sailpoint(job: Job, markers) -> bool:
    """True if the role's primary tool is SailPoint (IIQ or ISC).

    Title may say "IAM Engineer/Developer" — what matters is that a SailPoint
    product marker appears in the title or description.
    """
    blob = " ".join([_norm(job.title), _norm(job.description)])
    return any(m and m.lower() in blob for m in markers)


# Large IT staffing / consulting / services firms that routinely post SailPoint
# roles for their clients. Always applied, on top of consulting_firm_keywords.
_BUILTIN_FIRMS = (
    "accenture", "deloitte", "kpmg", "pwc", "pricewaterhouse", "ernst & young",
    "capgemini", "cognizant", "infosys", "wipro", "tata consultancy", "tcs",
    "hcl", "tech mahindra", "ltimindtree", "mphasis", "epam", "guidehouse",
    "booz allen", "teksystems", "insight global", "robert half", "randstad",
    "kforce", "apex systems", "experis", "collabera", "cybercoders",
    "spectraforce", "intellibee", "akaasa", "apexon", "convergenz", "simeio",
    "idmworks", "sdg corporation", "persistent systems",
)
# Company-name patterns that almost always mean IT staffing / consulting.
_STAFFING_NAME_RE = re.compile(
    r"\b(consult(ing|ants?|ancy)|staffing|recruit(ing|ers?|ment)|talent|workforce|"
    r"infotech|manpower|outsourc\w*)\b|"
    r"\b(it|tech|infotech|info) (solutions|associates|services|consultants)\b")
# Phrases that only staffing / contract postings use.
_STAFFING_RE = re.compile(
    r"\bc2c\b|\bc2h\b|corp(oration)?[\s-]+to[\s-]+corp|\b1099\b|"
    r"no\s+(3rd|third)[\s-]*part(y|ies)|contract[\s-]+to[\s-]+hire|"
    r"\bour client\b|\bend client\b|on behalf of (our|a) client|"
    # W2 only in a staffing sense ("W2 only", "must be on W2", "C2C/W2"),
    # not e.g. "W-2 forms" in an HR/payroll system description.
    r"(must be|only|be on|candidates?)\s+(on\s+)?w-?2\b|"
    r"\bw-?2\s+(only|candidates?|basis|positions?|contract\w*|employment)\b")
_TITLE_W2_RE = re.compile(r"\bw-?2\b")


def detect_staffing(job: Job, firm_keywords, signals) -> tuple[bool, str]:
    """Detect staffing/consulting body-shops by firm name or staffing language.

    Returns (is_staffing, why).
    """
    company = _norm(job.company)
    m = _STAFFING_NAME_RE.search(company)
    if m:
        return True, f"name: {m.group(0)}"
    for firm in list(firm_keywords or []) + list(_BUILTIN_FIRMS):
        f = (firm or "").lower()
        if f and re.search(rf"(?<![a-z]){re.escape(f)}(?![a-z])", company):
            return True, f"firm: {firm}"
    if _TITLE_W2_RE.search(_norm(job.title)):
        return True, "signal: W2 in title"
    blob = " ".join([_norm(job.title), _norm(job.description[:1500])])
    m = _STAFFING_RE.search(blob)
    if m:
        return True, f"signal: {m.group(0)}"
    for sig in signals or []:
        if sig and sig.lower() in blob:
            return True, f"signal: {sig}"
    return False, ""


def is_us(job: Job) -> bool:
    """True if the posting looks US-eligible (incl. worldwide-remote)."""
    loc = _norm(job.location)
    blob = " ".join([loc, _norm(job.description[:600])])
    if any(m in blob for m in _US_MARKERS):
        return True
    if any(m in blob for m in _GLOBAL_MARKERS):
        return True  # worldwide remote includes the US
    # A bare "us"/"usa" token in the *location* field (e.g. "Remote - US", "US")
    # almost always means United States. Aggregators (JSearch) often report
    # remote US roles this way, so don't drop them as "not US-eligible".
    if set(re.split(r"[^a-z]+", loc)) & {"us", "usa"}:
        return True
    tokens = set(re.split(r"[^a-z]+", blob))
    if tokens & _US_STATES:
        return True
    # Abbreviations are noisy; only trust them next to a comma/paren or "remote".
    if re.search(r"\b(" + "|".join(_US_STATE_ABBR) + r")\b", loc):
        return True
    return False


def passes_hard_filters(job: Job, criteria) -> tuple[bool, str]:
    """Apply true dealbreakers (drop). Returns (kept, reason_if_dropped).

    Hard drops:
      - not SailPoint-related (primary tool must be SailPoint), if enabled
      - not US-eligible (work authorization), if us_only
      - dealbreaker keywords / explicitly excluded companies
      - staffing/consulting firms (firm name or staffing language in description)
    """
    # Resolve workplace early so rank.py can flag remote-unconfirmed jobs.
    job.workplace = detect_workplace(job) or job.workplace

    if getattr(criteria, "require_sailpoint", False):
        markers = getattr(criteria, "sailpoint_markers", []) or []
        if markers and not is_sailpoint(job, markers):
            return False, "not SailPoint"

    if criteria.us_only and not is_us(job):
        return False, "not US-eligible"

    blob = " ".join([_norm(job.title), _norm(job.company), _norm(job.description[:1200])])
    for word in criteria.dealbreaker_keywords:
        if word and word.lower() in blob:
            return False, f"dealbreaker: {word}"

    if criteria.exclude_companies:
        if _norm(job.company) in {c.lower() for c in criteria.exclude_companies}:
            return False, "excluded company"

    # Hard-drop staffing/consulting firms — no longer flag-and-demote.
    is_staffing, why = detect_staffing(
        job,
        criteria.consulting_firm_keywords,
        getattr(criteria, "staffing_signals", []),
    )
    if is_staffing:
        return False, f"staffing/consulting: {why}"

    return True, ""
