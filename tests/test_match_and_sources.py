"""Match rating, JSearch field parsing, blocked-site handling, newest-first sort."""

from jobpilot import verify as V
from jobpilot.config import Criteria
from jobpilot.match import match, skills_in
from jobpilot.models import Job
from jobpilot.rank import rescore
from jobpilot.sources.jsearch import JSearchSource


def test_match_rating():
    resume = skills_in("SailPoint IdentityIQ, BeanShell, Java, Okta, SAML, RBAC, SQL")
    m = match("IdentityIQ developer: BeanShell, Java, Terraform and Python; remote access VPN.",
              resume)
    assert m.pct == 60 and m.missing == ["Python", "Terraform"]
    assert m.label == "Good match" and m.band == "mid"
    assert match("Great culture, free snacks.", resume).pct is None
    assert "Java" not in skills_in("JavaScript developer")
    assert "Entra ID / Azure AD" in skills_in("Azure AD") and "Azure" not in skills_in("Azure AD")


def test_jsearch_posted_and_direct_link():
    j = {"job_posted_at_datetime_utc": "2026-12-08T10:00:00.000Z"}
    assert JSearchSource._posted(j) == "2026-12-08T10:00:00.000Z"
    assert JSearchSource._posted({"job_posted_at_timestamp": 1765188000}).startswith("2025-12-08")
    assert JSearchSource._posted({}) == ""
    opts = {"job_apply_link": "https://www.linkedin.com/jobs/view/1", "job_apply_is_direct": False,
            "apply_options": [{"publisher": "LinkedIn", "apply_link": "https://linkedin.com/x",
                               "is_direct": False},
                              {"publisher": "Acme Careers", "apply_link":
                               "https://acme.wd5.myworkdayjobs.com/x/job/1", "is_direct": True}]}
    assert JSearchSource._direct_link(opts) == "https://acme.wd5.myworkdayjobs.com/x/job/1"
    alt = {"apply_options": [{"title": "Acme", "link": "https://jobs.lever.co/acme/1",
                              "is_direct": True}]}
    assert JSearchSource._direct_link(alt) == "https://jobs.lever.co/acme/1"
    assert JSearchSource._direct_link({"job_apply_link": "https://a.com", "job_apply_is_direct": True}) == "https://a.com"


class _Resp:
    def __init__(self, status, url, text=""):
        self.status_code, self.url, self.text = status, url, text


class _Sess:
    def __init__(self, resp):
        self.resp, self.asked = resp, []

    def get(self, url, **kw):
        self.asked.append(url)
        return self.resp


def test_blocked_site_is_unknown_not_dead():
    j = Job(source="jsearch", title="SailPoint Engineer", company="Acme",
            url="https://www.linkedin.com/jobs/view/1", description="SailPoint IdentityIQ")
    v = V.verify_job(j, Criteria(), _Sess(_Resp(403, j.url)))
    assert v.blocked and not v.ok and v.note == "site blocks automated checks"
    V.apply_verification(j, v)
    assert j.link_ok is None
    rescore([j], Criteria(min_score=0))
    assert not any(f.startswith("link") for f in j.flags)


def test_direct_apply_link_is_checked_first_and_counts_as_direct():
    j = Job(source="jsearch", title="SailPoint Engineer", company="Rockland Trust",
            url="https://www.linkedin.com/jobs/view/1", description="SailPoint IdentityIQ",
            apply_url="https://rtc.wd5.myworkdayjobs.com/External/job/123")
    s = _Sess(_Resp(200, j.apply_url, "<html>" + "x" * 3000 + "</html>"))
    v = V.verify_job(j, Criteria(), s)
    assert s.asked == [j.apply_url]
    assert v.ats == "workday" and v.employer_type == "direct"


def test_dashboard_newest_first(tmp_path, monkeypatch):
    import re
    from jobpilot import dashboard as D
    from jobpilot.db import DB

    monkeypatch.setenv("JOBPILOT_PROFILE_DIR", str(tmp_path / "p"))
    db = DB(str(tmp_path / "t.db"))
    for title, posted, score in (("Old Role", "2026-11-01T00:00:00Z", 99),
                                 ("Fresh Role", "2026-12-08T00:00:00Z", 50),
                                 ("Middle Role", "2026-12-01T00:00:00Z", 70)):
        db.upsert(Job(source="x", title=title, company="C", url=f"https://u/{title}",
                      posted_at=posted, score=score))
    db.close()
    client = D.create_app(str(tmp_path / "t.db")).test_client()
    html = client.get("/queue?status=new").get_data(as_text=True)
    order = re.findall(r"(Fresh|Middle|Old) Role</a>", html)
    assert order == ["Fresh", "Middle", "Old"]
    assert client.get("/queue?status=new&sort=bogus").status_code == 404
