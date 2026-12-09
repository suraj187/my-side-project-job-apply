"""Dashboard: queue, status flow, tailor/apply hooks, and the security guards."""

import re

import pytest

from jobpilot import dashboard as D
from jobpilot.db import DB
from jobpilot.models import Job


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBPILOT_PROFILE_DIR", str(tmp_path / "profile"))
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


def test_queue_lists_jobs_with_badges(env):
    client, token, dbp, gk, ek = env
    html = client.get("/queue?status=new").get_data(as_text=True)
    assert "SailPoint IAM Engineer" in html and "Direct" in html and "Remote ✓" in html
    assert "$150,000 – $170,000/yr" in html
    assert html.index("SailPoint IAM Engineer") < html.index("Evil Inc")   # tier 1 first


def test_untrusted_text_is_escaped(env):
    client, token, dbp, gk, ek = env
    q = client.get("/queue?status=new").get_data(as_text=True)
    page = client.get(f"/job/{ek}").get_data(as_text=True)
    for html in (q, page):
        assert "<script>alert(1)" not in html
        assert "<img src=x" not in html
    assert 'href="javascript:' not in page


def test_guards_reject_foreign_host_and_missing_token(env):
    client, token, dbp, gk, ek = env
    assert client.get("/queue", headers={"Host": "evil.example"}).status_code == 403
    assert client.post(f"/job/{gk}/status", data={"status": "approved"}).status_code == 403
    assert client.post(f"/job/{gk}/status",
                       data={"status": "approved", "t": "wrong"}).status_code == 403
    assert DB(dbp).get(gk)["status"] == "new"


def test_status_flow(env):
    client, token, dbp, gk, ek = env
    r = client.post(f"/job/{gk}/status", data={"status": "approved", "t": token})
    assert r.status_code == 302 and DB(dbp).get(gk)["status"] == "approved"
    html = client.get("/queue?status=approved").get_data(as_text=True)
    assert "Tailor resume" in html and "Apply ↗" in html
    client.post(f"/job/{gk}/status", data={"status": "applied", "t": token})
    row = DB(dbp).get(gk)
    assert row["status"] == "applied" and row["applied_at"]
    assert "Applied this week: <b>1</b>" in client.get("/queue?status=applied").get_data(as_text=True)
    assert client.post(f"/job/{gk}/status", data={"status": "bogus", "t": token}).status_code == 400


def test_tailor_runs_in_background(env, monkeypatch):
    client, token, dbp, gk, ek = env
    done = []

    def fake(db_path, key, runner=None):
        with D._db(db_path) as db:
            db.update_fields(key, tailor_state="done", tailor_note="Check: terraform",
                             resume_path="/nowhere/resume.pdf")
        done.append(key)

    monkeypatch.setattr(D, "tailor_job_in_db", fake)
    client.post(f"/job/{gk}/status", data={"status": "approved", "t": token})
    client.post(f"/job/{gk}/tailor", data={"t": token})
    import time
    for _ in range(50):
        if done:
            break
        time.sleep(0.02)
    assert done == [gk]
    html = client.get(f"/job/{gk}").get_data(as_text=True)
    assert "tailored ↗" in html and "Check: terraform" in html
    # resume download is confined to the profile folder
    assert client.get(f"/job/{gk}/resume").status_code == 404


def test_apply_launches_once(env, monkeypatch):
    client, token, dbp, gk, ek = env
    launched = []

    class P:
        def __init__(self, cmd, cwd=None):
            launched.append(cmd)
        def poll(self):
            return None          # still running

    monkeypatch.setattr(D.subprocess, "Popen", P)
    client.post(f"/job/{gk}/apply", data={"t": token})
    client.post(f"/job/{gk}/apply", data={"t": token})
    assert len(launched) == 1 and launched[0][-2:] == ["apply", gk]


def test_mark_company_consultancy_skips_its_jobs(env):
    client, token, dbp, gk, ek = env
    client.post("/company", data={"t": token, "company": "Acme Corp",
                                  "verdict": "consultancy", "back": gk})
    db = DB(dbp)
    assert db.get(gk)["status"] == "skipped"
    assert db.company_verdict("Acme Corp")["source"] == "user"


def test_interrupted_tailoring_is_reset(tmp_path):
    dbp = str(tmp_path / "t.db")
    db = DB(dbp)
    j = Job(source="x", title="t", company="c", url="https://u")
    db.upsert(j)
    db.update_fields(j.dedup_key, tailor_state="running")
    db.close()
    D.create_app(dbp)
    assert DB(dbp).get(j.dedup_key)["tailor_state"] == "error"
