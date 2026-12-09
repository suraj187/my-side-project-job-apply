"""Verification: JSON-LD parsing, remote/salary/employer rules, pipeline wiring."""

import json
import sqlite3

from jobpilot.config import Criteria
from jobpilot.db import DB
from jobpilot.models import Job
from jobpilot import verify as V


def _page(posting: dict, body: str = "") -> str:
    filler = "<p>" + ("Lorem ipsum dolor sit amet. " * 80) + "</p>"
    return (f"<html><head><script type='application/ld+json'>{json.dumps(posting)}"
            f"</script></head><body>{body}{filler}</body></html>")


class FakeResp:
    def __init__(self, text, url, status=200):
        self.text, self.url, self.status_code = text, url, status


class FakeSession:
    def __init__(self, pages):
        self.pages = pages  # url -> (html, final_url, status)

    def get(self, url, **kw):
        html, final, status = self.pages[url]
        return FakeResp(html, final, status)


CRIT = Criteria(consulting_firm_keywords=["apex systems"], min_score=0)


def test_detect_ats():
    assert V.detect_ats("https://boards.greenhouse.io/acme/jobs/1") == "greenhouse"
    assert V.detect_ats("https://job-boards.greenhouse.io/acme/jobs/1") == "greenhouse"
    assert V.detect_ats("https://jobs.lever.co/acme/abc") == "lever"
    assert V.detect_ats("https://acme.wd5.myworkdayjobs.com/en-US/x/job/1") == "workday"
    assert V.detect_ats("https://jobs.ashbyhq.com/acme/1") == "ashby"
    assert V.detect_ats("https://example.com/careers/1") == "other"


def test_jsonld_graph_and_salary_year():
    posting = {"@context": "https://schema.org", "@graph": [
        {"@type": "Organization", "name": "x"},
        {"@type": "JobPosting", "title": "IAM Engineer",
         "jobLocationType": "TELECOMMUTE",
         "baseSalary": {"@type": "MonetaryAmount", "currency": "USD",
                        "value": {"@type": "QuantitativeValue", "minValue": 150000,
                                  "maxValue": 180000, "unitText": "YEAR"}}}]}
    found = V.find_job_posting(_page(posting))
    assert found and found["title"] == "IAM Engineer"
    assert V.salary_from_ld(found) == "$150,000 – $180,000/yr"
    assert V.remote_from(found, "", "IAM Engineer") == "remote"


def test_salary_hourly_and_text_fallback():
    p = {"baseSalary": {"currency": "USD", "value": {"value": 85, "unitText": "HOUR"}}}
    assert V.salary_from_ld(p) == "$85.00/hr"
    assert V.salary_from_text("Pay range: $140,000 - $175,000 base") == "$140,000 – $175,000"
    assert V.salary_from_text("between $140k to $160k") == "$140k – $160k"


def test_remote_rules():
    # "remote access" (VPN) must not count as remote.
    assert V.remote_from(None, "Manage remote access and VPN policies.", "IAM Engineer") == "unknown"
    assert V.remote_from(None, "This role is hybrid, 3 days in office.", "IAM Engineer") == "hybrid"
    assert V.remote_from(None, "Fully remote within the US.", "IAM Engineer") == "remote"
    assert V.remote_from(None, "Remote but hybrid for local hires", "Remote IAM Eng") == "hybrid"
    assert V.remote_from(None, "This position is on-site in Dallas.", "IAM Engineer") == "onsite"


def test_ats_matches_company():
    assert V.ats_matches_company("https://boards.greenhouse.io/acmecorp/jobs/1",
                                 "greenhouse", "Acme Corp")
    assert V.ats_matches_company("https://lilly.wd5.myworkdayjobs.com/x/job/1",
                                 "workday", "Eli Lilly and Company")
    assert not V.ats_matches_company("https://boards.greenhouse.io/othercorp/jobs/1",
                                     "greenhouse", "Acme Corp")
    assert not V.ats_matches_company("https://www.linkedin.com/jobs/view/1",
                                     "linkedin", "Acme Corp")


def test_classify_employer():
    v, why = V.classify_employer("Vantage Point Consulting", "", "IAM Eng",
                                 "https://x.com", "other", CRIT)
    assert v == "consultancy" and "consult" in why
    v, _ = V.classify_employer("Apex Systems", "", "IAM Eng", "https://x.com", "other", CRIT)
    assert v == "consultancy"
    v, _ = V.classify_employer("Nestor", "Work at the end client site, our client is a bank.",
                               "SailPoint Developer", "https://x.com", "other", CRIT)
    assert v == "consultancy"
    v, _ = V.classify_employer("Acme Corp", "Join our IAM team.", "IAM Engineer",
                               "https://boards.greenhouse.io/acmecorp/jobs/1", "greenhouse", CRIT)
    assert v == "direct"
    v, _ = V.classify_employer("Acme Corp", "Join our IAM team.", "IAM Engineer",
                               "https://www.linkedin.com/jobs/view/1", "linkedin", CRIT)
    assert v == "unknown"


def test_verify_job_end_to_end_and_expiry():
    live = _page({"@type": "JobPosting", "jobLocationType": "TELECOMMUTE",
                  "description": "<p>SailPoint IdentityIQ engineer. " + "x " * 400 + "</p>",
                  "hiringOrganization": {"name": "Acme Corp"},
                  "baseSalary": {"currency": "USD", "value": {"minValue": 150000,
                                                              "maxValue": 170000,
                                                              "unitText": "YEAR"}}})
    expired = _page({"@type": "JobPosting", "validThrough": "2020-01-01T00:00:00Z"})
    s = FakeSession({
        "https://short/1": (live, "https://boards.greenhouse.io/acmecorp/jobs/1", 200),
        "https://short/2": (expired, "https://jobs.lever.co/acmecorp/2", 200),
        "https://short/3": ("", "https://short/3", 404),
    })
    j1 = Job(source="adzuna", title="IAM Engineer", company="Acme Corp",
             url="https://short/1", description="short snippet")
    v = V.verify_job(j1, CRIT, s)
    assert v.ok and v.ats == "greenhouse" and v.remote == "remote"
    assert v.salary == "$150,000 – $170,000/yr"
    assert v.employer_type == "direct"
    assert v.description.startswith("SailPoint IdentityIQ engineer")
    V.apply_verification(j1, v)
    assert j1.workplace == "remote" and j1.comp == v.salary and j1.link_ok is True

    v2 = V.verify_job(Job(source="x", title="t", company="Acme Corp",
                          url="https://short/2"), CRIT, s)
    assert not v2.ok and v2.note == "posting expired"
    v3 = V.verify_job(Job(source="x", title="t", company="c", url="https://short/3"), CRIT, s)
    assert not v3.ok and v3.note == "HTTP 404"


def test_pipeline_verify_new_drops_consultancy_and_honors_user(tmp_path, monkeypatch):
    from jobpilot import pipeline

    db = DB(str(tmp_path / "t.db"))
    good = Job(source="jsearch", title="SailPoint IAM Engineer", company="Acme Corp",
               url="https://a/1", description="SailPoint IdentityIQ")
    consult = Job(source="jsearch", title="SailPoint Developer", company="Phase2 Partners",
                  url="https://a/2", description="SailPoint")
    marked = Job(source="jsearch", title="SailPoint Engineer", company="Shady LLC",
                 url="https://a/3", description="SailPoint")
    db.set_company_verdict("Shady LLC", "consultancy", "marked by you", source="user")

    def fake_verify(jobs, criteria, max_workers=8):
        out = {}
        for j in jobs:
            vv = V.Verification(ok=True, note="ok", final_url=j.url, ats="other",
                                remote="remote")
            if j.company == "Phase2 Partners":
                vv.employer_type, vv.employer_reason = "consultancy", "client language"
            else:
                vv.employer_type, vv.employer_reason = "direct", "own board"
            out[j.dedup_key] = vv
        return out

    monkeypatch.setattr(V, "verify_jobs", fake_verify)
    out = pipeline._verify_new([good, consult, marked], db, Criteria(min_score=0))
    assert [j.company for j in out] == ["Acme Corp"]
    assert out[0].employer_type == "direct" and out[0].workplace == "remote"
    assert db.company_verdict("Phase2 Partners")["verdict"] == "consultancy"
    # An automatic verdict must never overwrite the user's.
    db.set_company_verdict("Shady LLC", "direct", "auto", source="auto")
    assert db.company_verdict("Shady LLC")["verdict"] == "consultancy"
    db.close()


def test_db_migrates_old_schema(tmp_path):
    p = str(tmp_path / "old.db")
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE jobs (dedup_key TEXT PRIMARY KEY, source TEXT, title TEXT,"
              " company TEXT, url TEXT, location TEXT, workplace TEXT, comp TEXT,"
              " posted_at TEXT, external_id TEXT, score INTEGER, reason TEXT, flags TEXT,"
              " status TEXT, first_seen TEXT, last_seen TEXT)")
    c.commit()
    c.close()
    db = DB(p)
    cols = {r["name"] for r in db.conn.execute("PRAGMA table_info(jobs)")}
    for col in ("publisher", "description", "employer_type", "applied_at",
                "resume_path", "tailor_state"):
        assert col in cols
    j = Job(source="x", title="t", company="c", url="https://u", employer_type="direct")
    assert db.upsert(j)
    assert db.get(j.dedup_key)["employer_type"] == "direct"
    assert db.find(j.dedup_key[:8])["title"] == "t"
    db.set_status(j.dedup_key, "applied")
    assert db.get(j.dedup_key)["applied_at"]
    db.close()


def test_cli_verify_never_erases_known_data(tmp_path, monkeypatch):
    """A failed fetch ("unknown" everything) must not overwrite earlier findings."""
    import argparse
    from jobpilot import cli

    dbp = str(tmp_path / "t.db")
    db = DB(dbp)
    j = Job(source="x", title="SailPoint Engineer", company="Acme", url="https://u",
            employer_type="direct", employer_reason="own board", remote_verified="remote",
            salary="$150,000/yr", ats="workday")
    db.upsert(j)
    db.close()
    monkeypatch.setattr(V, "verify_jobs", lambda jobs, crit, max_workers=8: {
        jobs[0].dedup_key: V.Verification(ok=False, note="unreachable")})
    cli._cmd_verify(argparse.Namespace(db=dbp, all=True, criteria="", companies=""))
    row = DB(dbp).get(j.dedup_key)
    assert (row["employer_type"], row["remote_verified"], row["salary"], row["ats"]) == \
        ("direct", "remote", "$150,000/yr", "workday")
    assert row["link_ok"] == 0 and row["link_note"] == "unreachable"
