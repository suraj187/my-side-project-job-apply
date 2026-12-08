"""Tailoring: prompt, output parsing, honesty check, billing env, files on disk."""

import os
from pathlib import Path

import pytest

from jobpilot import tailor as T

BASE = """# Jane Doe
jane@example.com · (555) 010-0000

## Summary
IAM engineer with 6 years on SailPoint IdentityIQ.

## Experience
### Acme Bank — IAM Engineer (2019–2025)
- Built BeanShell rules and workflows for joiner/mover/leaver in IdentityIQ 8.3.
- Integrated Workday and Active Directory connectors for 40,000 identities.
- Ran quarterly access certifications for SOX.
"""

JOB = ("We need a SailPoint engineer with IdentityIQ, Workday integration, "
       "certifications and Terraform experience. " * 6)

MODEL_OUT = """Here is your tailored resume:

# Jane Doe
jane@example.com · (555) 010-0000

## Summary
SailPoint IdentityIQ engineer with 6 years building Workday-driven joiner/mover/leaver.

## Experience
### Acme Bank — IAM Engineer (2019–2025)
- Integrated Workday and Active Directory connectors for 40,000 identities.
- Built BeanShell rules and workflows for joiner/mover/leaver in IdentityIQ 8.3.
- Ran quarterly access certifications for SOX; Terraform.
===CHANGES===
- Moved the Workday bullet first
- Rewrote summary around Workday JML
"""


def test_prompt_contains_rules_and_marks_job_untrusted():
    p = T.build_prompt(BASE, "SailPoint Engineer", "Acme", JOB)
    assert "Use ONLY facts" in p and "untrusted" in p
    assert "<base_resume>" in p and "<job_posting>" in p and T.CHANGES_MARK in p


def test_parse_output_strips_chatter_and_splits_changes():
    resume, changes = T.parse_output(MODEL_OUT)
    assert resume.startswith("# Jane Doe")
    assert T.CHANGES_MARK not in resume
    assert changes == ["Moved the Workday bullet first", "Rewrote summary around Workday JML"]
    fenced = "```markdown\n" + MODEL_OUT.split("Here is your tailored resume:\n\n")[1] + "\n```"
    assert T.parse_output(fenced)[0].startswith("# Jane Doe")


def test_new_words_flags_job_terms_not_in_base():
    resume, _ = T.parse_output(MODEL_OUT)
    fresh, from_job = T.new_words(BASE, resume, JOB)
    assert "terraform" in from_job          # added from the ad, not in base: flag it
    assert "workday" not in fresh           # already in base resume: fine
    assert "40,000" not in fresh


def test_subscription_env_strips_api_billing(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "x")
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    env = T.subscription_env()
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env
    assert "PATH" in env


def test_tailor_writes_files_with_fake_runner(tmp_path, monkeypatch):
    (tmp_path / "resume.md").write_text(BASE)
    monkeypatch.setattr(T, "render_pdf", lambda html, out: False)
    res = T.tailor("abcdef1234567890", "SailPoint Engineer", "Acme", JOB,
                   pdir=tmp_path, runner=lambda prompt: MODEL_OUT)
    d = tmp_path / "tailored" / "abcdef123456"
    assert res.md_path == d / "resume.md" and res.pdf_path is None
    assert (d / "resume.md").read_text().startswith("# Jane Doe")
    review = (d / "review.txt").read_text()
    assert "terraform" in review and "Moved the Workday bullet first" in review
    assert (d / "resume.html").exists()


def test_tailor_refuses_without_resume_or_description(tmp_path):
    with pytest.raises(T.TailorError, match="No base resume"):
        T.tailor("k" * 12, "t", "c", JOB, pdir=tmp_path, runner=lambda p: MODEL_OUT)
    (tmp_path / "resume.md").write_text(BASE)
    with pytest.raises(T.TailorError, match="no usable description"):
        T.tailor("k" * 12, "t", "c", "short", pdir=tmp_path, runner=lambda p: MODEL_OUT)


def test_tailor_job_in_db_records_state(tmp_path, monkeypatch):
    from jobpilot.db import DB
    from jobpilot.models import Job

    monkeypatch.setenv("JOBPILOT_PROFILE_DIR", str(tmp_path))
    (tmp_path / "resume.md").write_text(BASE)
    monkeypatch.setattr(T, "render_pdf", lambda html, out: False)
    dbp = str(tmp_path / "t.db")
    db = DB(dbp)
    j = Job(source="x", title="SailPoint Engineer", company="Acme", url="https://u",
            description=JOB)
    db.upsert(j)
    db.close()
    T.tailor_job_in_db(dbp, j.dedup_key, runner=lambda p: MODEL_OUT)
    row = DB(dbp).get(j.dedup_key)
    assert row["tailor_state"] == "done" and row["resume_path"].endswith("resume.md")
    assert "terraform" in row["tailor_note"]

    with pytest.raises(T.TailorError):
        T.tailor_job_in_db(dbp, j.dedup_key, runner=lambda p: "nope")
    assert DB(dbp).get(j.dedup_key)["tailor_state"] == "error"


@pytest.mark.skipif(not os.environ.get("JOBPILOT_CHROMIUM"),
                    reason="set JOBPILOT_CHROMIUM to a Chromium binary to run")
def test_render_pdf_real(tmp_path):
    out = tmp_path / "r.pdf"
    assert T.render_pdf(T.markdown_to_html(BASE), out)
    assert out.read_bytes()[:4] == b"%PDF"
