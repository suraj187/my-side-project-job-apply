"""Assisted apply: answer matching, and a real browser filling a fixture form."""

import os
from pathlib import Path

import pytest

from jobpilot import apply as A

FIXTURE = Path(__file__).parent / "fixtures" / "greenhouse_form.html"
CHROMIUM = os.environ.get("JOBPILOT_CHROMIUM")

PROFILE = {
    "first_name": "Jane", "last_name": "Doe", "email": "jane@example.com",
    "phone": "555-010-0000", "linkedin": "https://linkedin.com/in/janedoe",
    "city": "Austin", "state": "TX", "current_company": "Acme Bank",
    "work_authorized_us": "Yes", "needs_sponsorship": "No",
    "salary_expectation": "150000", "how_did_you_hear": "LinkedIn",
    "eeo": {"gender": "Decline to self-identify"},
    "custom": [{"match": "clearance", "answer": "No"}],
}


def test_answer_for_rules_and_order():
    assert A.answer_for("First Name *", PROFILE) == ("Jane", "first_name")
    assert A.answer_for("Full name", PROFILE)[0] == "Jane Doe"
    assert A.answer_for("Location (City)", PROFILE)[0] == "Austin, TX"
    # Sponsorship wording often also says "authorized"; sponsorship must win.
    assert A.answer_for("Are you authorized to work in the US, or will you require "
                        "sponsorship?", PROFILE)[1] == "needs_sponsorship"
    assert A.answer_for("Are you legally authorized to work in the US?", PROFILE)[0] == "Yes"
    assert A.answer_for("Do you have a security clearance?", PROFILE)[0] == "No"
    assert A.answer_for("Phone type", PROFILE) == (None, "")
    assert A.answer_for("Why do you want to work here?", PROFILE) == (None, "")
    # EEO defaults to decline even when not set.
    assert A.answer_for("Veteran status", PROFILE)[0].startswith("Decline")


def test_pick_option():
    assert A.pick_option(["Select...", "Yes", "No"], "Yes") == 1
    assert A.pick_option(["Yes, I am", "No, I am not"], "No") == 1
    assert A.pick_option(["Male", "Female", "I don't wish to answer"], "Decline to self-identify") == 2
    assert A.pick_option(["Select...", "Maybe"], "Yes") is None
    assert A.pick_option(["LinkedIn", "Indeed"], "linkedin") == 0


def test_resume_for_prefers_tailored_and_never_crosses_people(tmp_path, monkeypatch):
    from jobpilot import profiles as P

    monkeypatch.setenv("JOBPILOT_PROFILE_DIR", str(tmp_path))
    (tmp_path / "answers.yaml").write_text("first_name: Suraj\n")
    (tmp_path / "resume.pdf").write_bytes(b"%PDF suraj")
    m = P.add_person("Mamata")
    (m.dir / "resume.pdf").write_bytes(b"%PDF mamata")
    main = P.get_person("main")
    tailored = tmp_path / "tailored" / "k" / "resume.pdf"
    tailored.parent.mkdir(parents=True)
    tailored.write_bytes(b"%PDF")

    assert A.resume_for({"resume_path": str(tailored)}, {}, main) == tailored
    assert A.resume_for(None, {}, main) == tmp_path / "resume.pdf"
    assert A.resume_for(None, {}, m) == m.dir / "resume.pdf"
    # A copied template pointing at profile/resume.pdf must NOT give her his resume.
    assert A.resume_for(None, {"resume_pdf": "profile/resume.pdf"}, m) == m.dir / "resume.pdf"
    assert A.resume_for({"resume_path": str(tailored)}, {}, m) == m.dir / "resume.pdf"
    (m.dir / "resume.pdf").unlink()
    assert A.resume_for(None, {"resume_pdf": str(tmp_path / "resume.pdf")}, m) is None


@pytest.mark.skipif(not CHROMIUM, reason="set JOBPILOT_CHROMIUM to run browser tests")
def test_browser_fills_form_and_never_submits(tmp_path):
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 test")
    s = A.AssistSession(FIXTURE.as_uri(), PROFILE, resume, headless=True,
                        user_data_dir=tmp_path / "browser", executable_path=CHROMIUM,
                        who="Jane")
    s.start()
    try:
        page = s._ctx.pages[0]
        assert "Applying as Jane" in page.locator("#jobpilot-toolbar #who").inner_text()
        page.locator("#jobpilot-toolbar #fill").click()   # the user clicks Fill
        for _ in range(20):
            s.step(100)
            if "Filled" in page.locator("#jobpilot-toolbar #msg").inner_text():
                break
        val = lambda sel: page.eval_on_selector(sel, "e => e.value")
        assert val("#first_name") == "Jane" and val("#last_name") == "Doe"
        assert val("#email") == "jane@example.com" and val("#li").startswith("https://")
        assert val("#company") == "Typed By Me"                   # never overwrite
        assert page.eval_on_selector("#resume", "e => e.files[0].name") == "resume.pdf"
        assert page.eval_on_selector("#cover", "e => e.files.length") == 0
        assert page.eval_on_selector("#auth", "e => e.value") == "Yes"
        assert page.is_checked("input[name=spons][value=n]")
        assert page.eval_on_selector("#gender", "e => e.value") == "Decline To Self Identify"
        assert page.evaluate("window.__hear") == "LinkedIn"           # custom combobox
        assert not page.is_checked("#consent")                        # consent is yours
        assert page.evaluate("window.__submitted") is None            # never submitted
        frame = page.frame_locator("#embed")
        assert frame.locator("#e2").input_value() == "jane@example.com"
        assert frame.locator("#q2").input_value() == "No"             # custom answer
        msg = page.locator("#jobpilot-toolbar #msg").inner_text()
        assert "why do you want to work at acme" in msg               # listed for you
        outline = page.eval_on_selector("#why", "e => e.style.outline")
        assert "solid" in outline                                     # outlined red

        page.locator("#jobpilot-toolbar #done").click()               # "I submitted it"
        for _ in range(20):
            if not s.step(100):
                break
        assert s.outcome == "submitted"
    finally:
        s.close()


@pytest.mark.skipif(not CHROMIUM, reason="set JOBPILOT_CHROMIUM to run browser tests")
def test_refuses_to_fill_on_linkedin(tmp_path):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROMIUM)
        page = b.new_page()
        page.route("https://www.linkedin.com/**", lambda r: r.fulfill(
            body="<label for=a>First name</label><input id=a>", content_type="text/html"))
        page.goto("https://www.linkedin.com/jobs/view/1")
        rep = A.fill_page(page, PROFILE, None)
        assert rep.filled == [] and "company's own application site" in rep.todo[0]
        assert page.input_value("#a") == ""
        b.close()


def test_assisted_apply_marks_only_that_person(tmp_path, monkeypatch):
    from jobpilot import profiles as P
    from jobpilot.db import DB
    from jobpilot.models import Job

    monkeypatch.setenv("JOBPILOT_PROFILE_DIR", str(tmp_path))
    (tmp_path / "answers.yaml").write_text("first_name: Suraj\n")
    P.add_person("Mamata")
    dbp = str(tmp_path / "t.db")
    db = DB(dbp)
    j = Job(source="x", title="SailPoint Engineer", company="Acme", url="https://u")
    db.upsert(j)
    db.close()
    seen = {}

    class FakeSession:
        def __init__(self, url, profile, resume, **kw):
            seen.update(kw, first=profile.get("first_name"))
            self.outcome = None
        def start(self):
            pass
        def step(self):
            self.outcome = "submitted"
            return False
        def close(self):
            pass

    monkeypatch.setattr(A, "AssistSession", FakeSession)
    assert A.assisted_apply(dbp, j.dedup_key, "mamata") == "submitted"
    assert seen["who"] == "Mamata" and seen["first"] == "Mamata"
    assert seen["user_data_dir"].name.endswith("-mamata")
    db = DB(dbp)
    assert db.app(j.dedup_key, "mamata")["status"] == "applied"
    assert db.app(j.dedup_key, "mamata")["applied_at"]
    assert db.app(j.dedup_key, "main") is None          # Suraj untouched
    assert "Mamata applied" in db.get(j.dedup_key)["notes"]
