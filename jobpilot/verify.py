"""Verify a posting by reading the posting page itself.

One GET per job answers the questions the job-board APIs answer badly:

- Is it really remote?  -> JSON-LD ``jobLocationType: TELECOMMUTE`` first, then
  strong phrases in the posting text ("hybrid", "3 days in office", ...).
- What does it pay?     -> JSON-LD ``baseSalary``, then a "$X - $Y" regex.
- Who is hiring?        -> direct employer vs consultancy/staffing firm, from
  firm names, staffing language, and whether the posting lives on the
  company's own ATS board (e.g. ``acme.wd5.myworkdayjobs.com`` for "Acme").
- Which ATS?            -> from the final URL (Greenhouse, Lever, Workday, ...),
  which also tells the assisted-apply step how the form behaves.
- Is the link alive?    -> HTTP status, expiry date, "no longer accepting" text.

Everything is rule-based: no LLM, no API key, no cost. Never raises.
"""

from __future__ import annotations

import concurrent.futures
import html as _html
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlsplit

import requests

from .filters import detect_staffing
from .linkcheck import _DEAD_MARKERS, _HEADERS, _MIN_BYTES
from .models import Job

log = logging.getLogger("jobpilot.verify")

_TIMEOUT = 15

# Host fragments -> ATS name. Order matters only for readability.
_ATS_HOSTS = (
    ("greenhouse", ("greenhouse.io",)),
    ("lever", ("lever.co",)),
    ("ashby", ("ashbyhq.com",)),
    ("workday", ("myworkdayjobs.com", "myworkdaysite.com", "workday.com")),
    ("icims", ("icims.com",)),
    ("smartrecruiters", ("smartrecruiters.com",)),
    ("successfactors", ("successfactors.com", "sapsf.com")),
    ("taleo", ("taleo.net",)),
    ("jobvite", ("jobvite.com",)),
    ("workable", ("workable.com",)),
    ("bamboohr", ("bamboohr.com",)),
    ("linkedin", ("linkedin.com",)),
    ("indeed", ("indeed.com",)),
    ("ziprecruiter", ("ziprecruiter.com",)),
    ("dice", ("dice.com",)),
    ("adzuna", ("adzuna.com",)),
)

# Company-name patterns that almost always mean an agency / consultancy.
_CONSULTANCY_NAME = re.compile(
    r"\b(consult(ing|ants?|ancy)|staffing|recruit(ing|ers?|ment)|talent|"
    r"workforce|infotech|info ?solutions|it services|manpower|outsourc\w*)\b")

# Posting language that points at a consultancy placing you with "a client".
_CLIENT_PHRASES = (
    "our client", "our clients", "end client", "client site", "client location",
    "on behalf of our", "implementation partner", "prime vendor",
    "for one of our", "consulting engagements", "billable",
)

_HYBRID_PHRASES = (
    "hybrid", "days in office", "days in the office", "days per week in",
    "days a week in", "in-office", "in office",
)
_ONSITE_PHRASES = ("on-site", "onsite", "on site", "must be located near",
                   "relocation required", "report to the office")
_REMOTE_PHRASES = ("fully remote", "100% remote", "remote-first", "remote first",
                   "work from anywhere in the us", "remote within the us",
                   "remote (us", "remote, us", "remote - us", "remote in the us")

_SALARY_RE = re.compile(
    r"\$\s?(\d{2,3}(?:,\d{3})+|\d{2,3}(?:\.\d)?\s?[kK])\s*(?:-|–|—|to)\s*"
    r"\$?\s?(\d{2,3}(?:,\d{3})+|\d{2,3}(?:\.\d)?\s?[kK])")

_LD_RE = re.compile(
    r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.I | re.S)


@dataclass
class Verification:
    ok: bool = False             # link resolved to a live posting
    note: str = ""
    blocked: bool = False        # site refused/timed out: unknown, NOT dead
    final_url: str = ""
    ats: str = "other"
    remote: str = "unknown"      # "remote" | "hybrid" | "onsite" | "unknown"
    salary: str = ""
    employer_type: str = "unknown"
    employer_reason: str = ""
    org_name: str = ""
    description: str = ""        # clean posting text (for tailoring)


# ----- small helpers ----------------------------------------------------------

def detect_ats(url: str) -> str:
    host = (urlsplit(url or "").netloc or "").lower()
    for name, frags in _ATS_HOSTS:
        if any(f in host for f in frags):
            return name
    return "other"


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw or "")
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>|</div>", "\n", raw)
    text = _html.unescape(re.sub(r"<[^>]+>", " ", raw))
    lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _iter_ld(obj: Any):
    if isinstance(obj, list):
        for o in obj:
            yield from _iter_ld(o)
    elif isinstance(obj, dict):
        yield obj
        if "@graph" in obj:
            yield from _iter_ld(obj["@graph"])


def find_job_posting(page_html: str) -> Optional[dict]:
    """Return the first schema.org JobPosting embedded in the page, if any."""
    for m in _LD_RE.finditer(page_html or ""):
        try:
            data = json.loads(m.group(1).strip())
        except Exception:
            continue
        for obj in _iter_ld(data):
            t = obj.get("@type")
            types = t if isinstance(t, list) else [t]
            if "JobPosting" in types:
                return obj
    return None


def _money(v: Any) -> Optional[float]:
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def salary_from_ld(posting: dict) -> str:
    base = posting.get("baseSalary") or posting.get("estimatedSalary")
    if isinstance(base, list):
        base = base[0] if base else None
    if not isinstance(base, dict):
        return ""
    value = base.get("value", base)
    if not isinstance(value, dict):
        value = {"value": value}
    lo = _money(value.get("minValue"))
    hi = _money(value.get("maxValue"))
    single = _money(value.get("value"))
    unit = str(value.get("unitText") or base.get("unitText") or "").upper()
    cur = str(base.get("currency") or "USD").upper()
    sym = "$" if cur == "USD" else f"{cur} "
    per = {"HOUR": "/hr", "YEAR": "/yr", "MONTH": "/mo", "WEEK": "/wk",
           "DAY": "/day"}.get(unit, "")
    fmt = (lambda x: f"{sym}{x:,.2f}") if unit == "HOUR" else (lambda x: f"{sym}{x:,.0f}")
    if lo and hi and lo != hi:
        return f"{fmt(lo)} – {fmt(hi)}{per}"
    amount = lo or hi or single
    return f"{fmt(amount)}{per}" if amount else ""


def salary_from_text(text: str) -> str:
    m = _SALARY_RE.search(text or "")
    if not m:
        return ""
    return f"${m.group(1).replace(' ', '')} – ${m.group(2).replace(' ', '')}"


def remote_from(posting: Optional[dict], text: str, title: str) -> str:
    if posting:
        jlt = posting.get("jobLocationType")
        jlts = jlt if isinstance(jlt, list) else [jlt]
        if any(str(x).upper() == "TELECOMMUTE" for x in jlts if x):
            return "remote"
    low = f"{title}\n{text}".lower()
    if any(p in low for p in _REMOTE_PHRASES) or "remote" in (title or "").lower():
        # A remote headline can still say "hybrid" lower down; hybrid wins.
        return "hybrid" if "hybrid" in low else "remote"
    if any(p in low for p in _HYBRID_PHRASES):
        return "hybrid"
    if any(p in low for p in _ONSITE_PHRASES):
        return "onsite"
    # A bare "remote" in the body is NOT evidence: IAM postings constantly say
    # "remote access" (VPN). Unclear stays unknown.
    return "unknown"


def ats_matches_company(final_url: str, ats: str, company: str) -> bool:
    """True when the posting sits on the company's own ATS board, e.g.
    ``boards.greenhouse.io/acme`` or ``acme.wd5.myworkdayjobs.com`` for Acme."""
    cs = _slug(company)
    if len(cs) < 3 or ats not in ("greenhouse", "lever", "ashby", "workday",
                                  "icims", "smartrecruiters", "jobvite",
                                  "workable", "bamboohr", "successfactors"):
        return False
    parts = urlsplit(final_url)
    host_first = (parts.netloc.split(".")[0] if parts.netloc else "")
    path_first = (parts.path.strip("/").split("/")[0] if parts.path else "")
    for cand in (host_first, path_first):
        c = _slug(cand)
        if len(c) >= 3 and (c in cs or cs in c or cs[:6] == c[:6]):
            return True
    return False


def classify_employer(company: str, text: str, title: str, final_url: str,
                      ats: str, criteria, direct_link: bool = False) -> tuple[str, str]:
    """Return (verdict, reason): "consultancy" | "direct" | "unknown"."""
    probe = Job(source="", title=title, company=company, url=final_url,
                description=text[:4000])
    is_staff, why = detect_staffing(
        probe, getattr(criteria, "consulting_firm_keywords", []),
        getattr(criteria, "staffing_signals", []))
    if is_staff:
        return "consultancy", why
    name = (company or "").lower()
    m = _CONSULTANCY_NAME.search(name)
    if m:
        return "consultancy", f"name: {m.group(0)}"
    low = (text or "").lower()
    hits = [p for p in _CLIENT_PHRASES if p in low]
    if len(hits) >= 1 and "consultant" in (title or "").lower():
        return "consultancy", f"consultant role + '{hits[0]}'"
    if len(hits) >= 2:
        return "consultancy", f"client language: {', '.join(hits[:2])}"
    if ats_matches_company(final_url, ats, company):
        return "direct", f"posted on {company}'s own {ats} board"
    if direct_link and ats not in ("linkedin", "indeed", "ziprecruiter", "dice",
                                   "adzuna", "other"):
        return "direct", f"applies on {company}'s own careers site ({ats})"
    if hits:
        return "unknown", f"mentions '{hits[0]}'"
    return "unknown", "not on the company's own careers site"


def _expired(posting: Optional[dict]) -> bool:
    if not posting or not posting.get("validThrough"):
        return False
    try:
        vt = datetime.fromisoformat(str(posting["validThrough"]).replace("Z", "+00:00"))
    except ValueError:
        return False
    if vt.tzinfo is None:
        vt = vt.replace(tzinfo=timezone.utc)
    return vt < datetime.now(timezone.utc)


# ----- main entry points ------------------------------------------------------

def verify_job(job: Job, criteria, session: Optional[requests.Session] = None) -> Verification:
    """Fetch the posting and fill a Verification. Never raises.

    Reads the company's own apply page (job.apply_url) when known: job boards
    like LinkedIn/Indeed block automated reads (HTTP 403), careers sites
    usually don't. A block or timeout means "couldn't check", not "dead".
    """
    target = job.apply_url or job.url
    v = Verification(final_url=target, ats=detect_ats(target))
    getter = session or requests
    page = ""
    try:
        resp = getter.get(target, headers=_HEADERS, timeout=_TIMEOUT,
                          allow_redirects=True)
        v.final_url = resp.url or target
        v.ats = detect_ats(v.final_url)
        page = resp.text or ""
        if resp.status_code in (401, 403, 405, 429, 999):
            v.note, v.blocked = "site blocks automated checks", True
        elif resp.status_code >= 400:
            v.note = f"HTTP {resp.status_code}"
        elif len(page) < _MIN_BYTES:
            v.note = "page looks empty"
        elif any(mk in page.lower() for mk in _DEAD_MARKERS):
            v.note = "posting expired"
        else:
            v.ok, v.note = True, "ok"
    except Exception as exc:
        v.note, v.blocked = "unreachable", True
        log.debug("verify fetch failed for %s (%s)", target, exc)

    posting = find_job_posting(page)
    if posting and _expired(posting):
        v.ok, v.note = False, "posting expired"

    ld_desc = html_to_text(str(posting.get("description", ""))) if posting else ""
    page_text = ld_desc or html_to_text(page)[:20000]
    # Prefer the fuller text, but never lose what the source API gave us.
    v.description = ld_desc if len(ld_desc) > len(job.description or "") else ""

    if posting:
        org = posting.get("hiringOrganization")
        if isinstance(org, dict):
            v.org_name = str(org.get("name") or "")
        v.salary = salary_from_ld(posting)
    if not v.salary:
        v.salary = salary_from_text(page_text) or salary_from_text(job.description)

    text = "\n".join([job.description or "", ld_desc])
    v.remote = remote_from(posting, text or page_text, job.title)
    v.employer_type, v.employer_reason = classify_employer(
        job.company, text or page_text, job.title, v.final_url, v.ats, criteria,
        direct_link=bool(job.apply_url))
    return v


def apply_verification(job: Job, v: Verification) -> None:
    """Copy a Verification onto the Job (fields the DB and email use)."""
    job.ats = v.ats
    job.remote_verified = v.remote
    job.salary = v.salary
    job.employer_type = v.employer_type
    job.employer_reason = v.employer_reason
    job.link_ok = None if v.blocked else v.ok
    job.link_note = v.note
    if v.description:
        job.description = v.description[:15000]
    if v.salary and not job.comp:
        job.comp = v.salary
    if v.remote == "remote":
        job.workplace, job.remote = "remote", True
    elif v.remote in ("hybrid", "onsite"):
        job.workplace = v.remote


def verify_jobs(jobs: list[Job], criteria, max_workers: int = 8) -> dict[str, Verification]:
    """Verify many jobs concurrently. Returns {dedup_key: Verification}."""
    out: dict[str, Verification] = {}
    if not jobs:
        return out
    with requests.Session() as s, \
            concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(verify_job, j, criteria, s): j for j in jobs}
        for fut in concurrent.futures.as_completed(futs):
            j = futs[fut]
            try:
                out[j.dedup_key] = fut.result()
            except Exception as exc:  # verify_job shouldn't raise; belt and braces
                log.warning("verify failed for %s (%s)", j.url, exc)
    return out
