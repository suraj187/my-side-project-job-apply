"""Dashboard: two people, shared triage, per-person apply/tailor, security guards."""

import re
import time

import pytest

from jobpilot import dashboard as D
from jobpilot import profiles as P
from jobpilot.db import DB
from jobpilot.models import Job


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBPILOT_PROFILE_DIR", str(tmp_path / "profile"))
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile" / "answers.yaml").write_text("first_name: Suraj\n")
    P.add_person("Mamata")
    dbp = str(tmp_path / "t.db")
    db = DB(dbp)
    good = Job(source="jsearch", title="SailPoint IAM Engineer", company="Acme Corp",
               url="https://boards.greenhouse.io/acme/jobs/1", publisher="LinkedIn",
               score=80, tier=1, employer_type="direct", employer_reason="own board",
               remote_verified="remote", salary="$150,000 – $170,000/yr",
               description="SailPoint IdentityIQ " * 30)
    evil = Job(source="adzuna", title="<script>alert(1)</script> Engineer",
               company="Evil Inc", url="javascript:alert(1)", score=60,
               employer_type="unknown", employer_reason='"><img src=x onerror=alert(2)>')
    db.upsert(good)
    db.upsert(evil)
    db.close()
    app = D.create_app(dbp)
    app.testing = True
    client = app.test_client()
    html = client.get("/queue?status=new").get_data(as_text=True)
    token = re.search(r'name="t" value="([^"]+)"', html).group(1)
    return client, token, dbp, good.dedup_key, evil.dedup_key


def _post(client, url, token, **data):
    return client.post(url, data={"t": token, **data})


def test_queue_lists_jobs_with_badges(env):
    client, token, dbp, gk, ek = env
    html = client.get("/queue?status=new&sort=source").get_data(as_text=True)
    assert "SailPoint IAM Engineer" in html and "Direct employer" in html
    assert "Company: <b>Acme Corp</b>" in html
    assert "$150,000 – $170,000/yr" in html
    assert html.index("SailPoint IAM Engineer") < html.index("Evil Inc")   # tier 1 first
    assert "Apply as" not in html          # New tab: just Approve / Skip


def test_untrusted_text_is_escaped(env):
    client, token, dbp, gk, ek = env
    _post(client, f"/job/{ek}/status", token, status="approved")
    q = client.get("/queue?status=approved").get_data(as_text=True)
    page = client.get(f"/job/{ek}").get_data(as_text=True)
    for html in (q, page):
        assert "<script>alert(1)" not in html
        assert "<img src=x" not in html
    assert 'href="javascript:' not in page


def test_guards_reject_foreign_host_and_missing_token(env):
    client, token, dbp, gk, ek = env
    assert client.get("/queue", headers={"Host": "evil.example"}).status_code == 403
    assert client.post(f"/job/{gk}/status", data={"status": "approved"}).status_code == 403
    assert _post(client, f"/job/{gk}/status", "wrong", status="approved").status_code == 403
    assert DB(dbp).get(gk)["status"] == "new"
    assert _post(client, f"/job/{gk}/app", token, person="nobody",
                 status="applied").status_code == 400


def test_two_people_flow(env):
    client, token, dbp, gk, ek = env
    _post(client, f"/job/{gk}/status", token, status="approved")
    html = client.get("/queue?status=approved").get_data(as_text=True)
    assert "Apply as Suraj ↗" in html and "Apply as Mamata ↗" in html

    _post(client, f"/job/{gk}/app", token, person="main", status="applied")
    db = DB(dbp)
    assert db.app(gk, "main")["status"] == "applied" and db.app(gk, "mamata") is None
    approved = client.get("/queue?status=approved").get_data(as_text=True)
    assert "SailPoint IAM Engineer" in approved          # Mamata still to apply
    assert "Apply as Mamata ↗" in approved and "Apply as Suraj ↗" not in approved
    applied = client.get("/queue?status=applied").get_data(as_text=True)
    assert "SailPoint IAM Engineer" in applied
    assert "<b>1</b><span>Suraj applied this week" in applied
    assert "<b>0</b><span>Mamata applied this week" in applied

    _post(client, f"/job/{gk}/app", token, person="mamata", status="applied")
    approved = client.get("/queue?status=approved").get_data(as_text=True)
    assert "SailPoint IAM Engineer" not in approved      # both applied: off the to-do list
    _post(client, f"/job/{gk}/app", token, person="mamata", status="interview")
    assert "SailPoint IAM Engineer" in client.get("/queue?status=interview").get_data(as_text=True)
    assert DB(dbp).app(gk, "main")["status"] == "applied"
    assert _post(client, f"/job/{gk}/status", token, status="applied").status_code == 400


def test_tailor_runs_per_person_in_background(env, monkeypatch):
    client, token, dbp, gk, ek = env
    done = []

    def fake(db_path, key, person, runner=None):
        with D._db(db_path) as db:
            db.update_app(key, person.slug, tailor_state="done",
                          tailor_note="Check: terraform",
                          resume_path=str(person.dir / "tailored" / "x" / "resume.pdf"))
        done.append(person.slug)

    monkeypatch.setattr(D, "tailor_job_in_db", fake)
    _post(client, f"/job/{gk}/status", token, status="approved")
    _post(client, f"/job/{gk}/tailor", token, person="mamata")
    for _ in range(50):
        if done:
            break
        time.sleep(0.02)
    assert done == ["mamata"]
    html = client.get(f"/job/{gk}").get_data(as_text=True)
    assert html.count("tailored resume ↗") == 1          # only Mamata's
    assert "Re-tailor" in html and ">Tailor<" in html     # Suraj still on base
    # file doesn't exist -> 404; and his route can't serve her file
    assert client.get(f"/job/{gk}/resume/mamata").status_code == 404
    assert client.get(f"/job/{gk}/resume/main").status_code == 404


def test_resume_route_refuses_other_persons_file(env):
    client, token, dbp, gk, ek = env
    root = P.profile_root()
    hers = root / "mamata" / "tailored" / "k" / "resume.pdf"
    hers.parent.mkdir(parents=True)
    hers.write_bytes(b"%PDF")
    with D._db(dbp) as db:
        db.update_app(gk, "main", resume_path=str(hers))     # wrong person's path
        db.update_app(gk, "mamata", resume_path=str(hers))
    assert client.get(f"/job/{gk}/resume/main").status_code == 404
    assert client.get(f"/job/{gk}/resume/mamata").status_code == 200


def test_apply_launches_once_per_person(env, monkeypatch):
    client, token, dbp, gk, ek = env
    launched = []

    class Proc:
        def __init__(self, cmd, cwd=None):
            launched.append(cmd)
        def poll(self):
            return None          # still running

    monkeypatch.setattr(D.subprocess, "Popen", Proc)
    _post(client, f"/job/{gk}/apply", token, person="main")
    _post(client, f"/job/{gk}/apply", token, person="main")
    _post(client, f"/job/{gk}/apply", token, person="mamata")
    assert len(launched) == 2
    assert launched[0][-4:] == ["apply", gk, "--as", "main"]
    assert launched[1][-2:] == ["--as", "mamata"]


def test_mark_company_consultancy_skips_its_jobs(env):
    client, token, dbp, gk, ek = env
    _post(client, "/company", token, company="Acme Corp", verdict="consultancy", back=gk)
    db = DB(dbp)
    assert db.get(gk)["status"] == "skipped"
    assert db.company_verdict("Acme Corp")["source"] == "user"


def test_interrupted_tailoring_is_reset(tmp_path):
    dbp = str(tmp_path / "t.db")
    db = DB(dbp)
    j = Job(source="x", title="t", company="c", url="https://u")
    db.upsert(j)
    db.update_app(j.dedup_key, "main", tailor_state="running")
    db.close()
    D.create_app(dbp)
    assert DB(dbp).app(j.dedup_key, "main")["tailor_state"] == "error"
