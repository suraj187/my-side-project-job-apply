"""Command-line entry point.

  python -m jobpilot.cli run --dry-run       # offline smoke test
  python -m jobpilot.cli run                  # real fetch (needs config)
  python -m jobpilot.cli list --status new    # show stored matches (with ids)
  python -m jobpilot.cli dashboard            # apply queue at http://127.0.0.1:8765
  python -m jobpilot.cli verify               # verify stored jobs not yet checked
  python -m jobpilot.cli tailor <id> [--as mamata]  # tailor resume (Claude Code, Pro)
  python -m jobpilot.cli apply <id> [--as mamata]   # browser fills; you submit
  python -m jobpilot.cli add-person Mamata    # another person applying from this Mac
  python -m jobpilot.cli people               # list profiles

<id> is the first 8+ characters of a job's id, as shown by `list` / the dashboard.
Set JOBPILOT_DB=~/.jobpilot.db once instead of passing --db every time.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from .config import load_settings
from .db import DB
from .pipeline import run

_DEFAULT_CRITERIA = "config/criteria.yaml"
_DEFAULT_COMPANIES = "config/companies.yaml"
_DEFAULT_DB = os.environ.get("JOBPILOT_DB", "jobpilot.db")


def _resolve(db: DB, ident: str):
    row = db.get(ident) or db.find(ident)
    if row is None:
        sys.exit(f"No single job matches id {ident!r}. Use `list` to see ids "
                 "(the first 8+ characters are enough).")
    return row


def _cmd_run(args) -> None:
    settings = load_settings(args.criteria, args.companies)
    result = run(settings, args.db, digest_dir=args.digest_dir, dry_run=args.dry_run)
    print(f"Fetched {result.fetched} · kept {result.after_filter} · "
          f"NEW {len(result.new_jobs)}")
    for j in result.new_jobs[:20]:
        print(f"  [{j.score:3d}] {j.title} — {j.company}  ({j.workplace or '?'})")
    print(f"Digest: {result.digest_path}")
    if args.notify:
        from .notify import notify_run
        fired = notify_run(result)
        print(f"Notified via: {', '.join(fired) or 'none (channels unavailable)'}")


def _cmd_list(args) -> None:
    db = DB(args.db)
    try:
        for row in db.recent(status=args.status, limit=args.limit):
            print(f"{row['dedup_key'][:10]}  [{row['score']:3d}] {row['title']} — "
                  f"{row['company']} ({row['status']})  {row['url']}")
    finally:
        db.close()


def _cmd_dashboard(args) -> None:
    from .dashboard import serve
    serve(args.db, port=args.port)


def _cmd_tailor(args) -> None:
    from .tailor import TailorError, tailor_job_in_db
    db = DB(args.db)
    try:
        row = _resolve(db, args.id)
    finally:
        db.close()
    who = _who(args)
    print(f"Tailoring {who.name}'s resume for: {row['title']} — {row['company']} "
          "(Claude Code, Pro plan)…")
    try:
        res = tailor_job_in_db(args.db, row["dedup_key"], who)
    except TailorError as exc:
        sys.exit(f"Tailoring failed: {exc}")
    print(f"Saved: {res.resume_path}")
    for c in res.changes:
        print(f"  - {c}")
    if res.job_words:
        print("Check these job-ad words that aren't in your base resume: "
              + ", ".join(res.job_words[:20]))


def _cmd_apply(args) -> None:
    from .apply import assisted_apply
    db = DB(args.db)
    try:
        row = _resolve(db, args.id)
    finally:
        db.close()
    who = _who(args)
    print(f"Opening as {who.name}: {row['title']} — {row['company']}\n"
          "Click Fill on each form page, review everything, Submit yourself, then "
          "click “I submitted it”.")
    outcome = assisted_apply(args.db, row["dedup_key"], who)
    print({"submitted": "Marked as applied.", "skip": "Left as is.",
           "closed": "Window closed; left as is."}.get(outcome, outcome))


def _who(args):
    from .profiles import get_person
    try:
        return get_person(getattr(args, "as_person", None))
    except ValueError as exc:
        sys.exit(str(exc))


def _cmd_add_person(args) -> None:
    from .profiles import add_person
    try:
        p = add_person(args.name)
    except ValueError as exc:
        sys.exit(str(exc))
    print(f"Added {p.name}. Next:\n"
          f"  open -e {p.answers_path}\n"
          f"  textutil -convert txt -output {p.dir / 'resume.md'} <their resume.docx>\n"
          f"  cp <their resume.pdf> {p.dir / 'resume.pdf'}")


def _cmd_people(args) -> None:
    from .profiles import list_people
    people = list_people()
    if not people:
        print("No profiles yet.")
    for p in people:
        files = [f for f in ("answers.yaml", "resume.md", "resume.pdf") if (p.dir / f).exists()]
        print(f"{p.name:12} (--as {p.slug:8}) {p.dir}  has: {', '.join(files)}")


def _cmd_verify(args) -> None:
    """Verify stored jobs that predate verification (or all with --all)."""
    from .rank import rescore
    from .verify import verify_jobs
    settings = load_settings(args.criteria, args.companies)
    db = DB(args.db)
    try:
        q = "SELECT * FROM jobs WHERE status IN ('new','approved')"
        if not args.all:
            q += " AND (employer_type IS NULL OR employer_type = '')"
        rows = db.conn.execute(q).fetchall()
        jobs = [_row_to_job(r) for r in rows]
        print(f"Verifying {len(jobs)} job(s)…")
        results = verify_jobs(jobs, settings.criteria)
        dropped = 0
        for job in jobs:
            v = results.get(job.dedup_key)
            if v is None:
                continue
            cached = db.company_verdict(job.company)
            if cached is not None and cached["source"] == "user":
                v.employer_type, v.employer_reason = cached["verdict"], "marked by you"
            elif v.employer_type in ("direct", "consultancy"):
                db.set_company_verdict(job.company, v.employer_type, v.employer_reason)
            # Only write what this check actually learned: a timeout or an
            # "unknown" must never erase what an earlier check found.
            prev = db.get(job.dedup_key)
            fields = dict(link_ok=None if v.blocked else int(v.ok), link_note=v.note)
            if v.ats != "other" or not prev["ats"]:
                fields["ats"] = v.ats
            if v.remote != "unknown" or not prev["remote_verified"]:
                fields["remote_verified"] = v.remote
            if v.salary:
                fields["salary"] = v.salary
            if v.employer_type != "unknown" or not prev["employer_type"]:
                fields["employer_type"] = v.employer_type
                fields["employer_reason"] = v.employer_reason
            if v.description:
                fields["description"] = v.description[:15000]
            db.update_fields(job.dedup_key, **fields)
            # Recompute score + flags from what's now known (clears stale ones
            # like "link HTTP 403" from before blocked sites were understood).
            fresh = _row_to_job(db.get(job.dedup_key))
            rescore([fresh], settings.criteria)
            db.update_fields(job.dedup_key, score=fresh.score, flags=",".join(fresh.flags))
            if v.employer_type == "consultancy" and settings.criteria.drop_consultancies:
                db.set_status(job.dedup_key, "skipped")
                dropped += 1
            print(f"  {job.dedup_key[:10]}  {v.employer_type:11} {v.remote:8} "
                  f"{(v.salary or '-'):24} {job.title[:50]} — {job.company}")
        print(f"Done. {dropped} consultancy job(s) moved to Skipped.")
    finally:
        db.close()


def _row_to_job(row):
    from .models import Job
    r = dict(row)
    return Job(
        source=r.get("source") or "", title=r.get("title") or "",
        company=r.get("company") or "", url=r.get("url") or "",
        location=r.get("location") or "", description=r.get("description") or "",
        remote=bool(r.get("remote", False)), workplace=r.get("workplace") or "",
        comp=r.get("comp") or "", posted_at=r.get("posted_at") or "",
        external_id=r.get("external_id") or "", publisher=r.get("publisher") or "",
        apply_url=r.get("apply_url") or "",
        score=r.get("score") or 0, reason=r.get("reason") or "",
        flags=(r["flags"].split(",") if r.get("flags") else []),
        ats=r.get("ats") or "", remote_verified=r.get("remote_verified") or "",
        salary=r.get("salary") or "", employer_type=r.get("employer_type") or "",
        employer_reason=r.get("employer_reason") or "",
        link_ok=None if r.get("link_ok") is None else bool(r["link_ok"]),
        link_note=r.get("link_note") or "",
    )


def _cmd_weekly(args) -> None:
    """Send weekly digest email with all jobs from past 7 days."""
    from datetime import datetime, timedelta, timezone
    from .models import Job
    from .notify import notify_weekly

    db = DB(args.db)
    try:
        # Get all jobs from past 7 days
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        rows = db.conn.execute(
            "SELECT * FROM jobs WHERE first_seen >= ? ORDER BY score DESC",
            (cutoff,)
        ).fetchall()

        jobs = [_row_to_job(row) for row in rows
                if (row["status"] or "new") not in ("skipped",)]

        print(f"Weekly digest: {len(jobs)} jobs from past 7 days")
        fired = notify_weekly(jobs)
        print(f"Notified via: {', '.join(fired) or 'none (channels unavailable)'}")
    finally:
        db.close()


def main(argv=None) -> None:
    logging.basicConfig(level=os.environ.get("JOBPILOT_LOG", "INFO"),
                        format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="jobpilot")
    p.add_argument("--criteria", default=_DEFAULT_CRITERIA)
    p.add_argument("--companies", default=_DEFAULT_COMPANIES)
    p.add_argument("--db", default=_DEFAULT_DB)
    sub = p.add_subparsers(dest="cmd", required=True)

    pr = sub.add_parser("run", help="fetch, rank, and store jobs")
    pr.add_argument("--dry-run", action="store_true", help="use offline fixtures")
    pr.add_argument("--digest-dir", default="digests")
    pr.add_argument("--notify", action="store_true",
                    help="send desktop ping + email (if SMTP_* env vars set)")
    pr.set_defaults(func=_cmd_run)

    pl = sub.add_parser("list", help="list stored jobs")
    pl.add_argument("--status", default=None)
    pl.add_argument("--limit", type=int, default=50)
    pl.set_defaults(func=_cmd_list)

    pw = sub.add_parser("weekly", help="send weekly digest email (past 7 days)")
    pw.set_defaults(func=_cmd_weekly)

    pd = sub.add_parser("dashboard", help="apply queue at http://127.0.0.1:8765")
    pd.add_argument("--port", type=int, default=8765)
    pd.set_defaults(func=_cmd_dashboard)

    pv = sub.add_parser("verify", help="verify stored jobs (remote/salary/employer)")
    pv.add_argument("--all", action="store_true", help="re-verify already-checked jobs too")
    pv.set_defaults(func=_cmd_verify)

    pt = sub.add_parser("tailor", help="tailor your resume for one job (Claude Pro)")
    pt.add_argument("id")
    pt.add_argument("--as", dest="as_person", help="whose resume (default: first profile)")
    pt.set_defaults(func=_cmd_tailor)

    pa = sub.add_parser("apply", help="open the job; browser fills, you submit")
    pa.add_argument("id")
    pa.add_argument("--as", dest="as_person", help="who is applying (default: first profile)")
    pa.set_defaults(func=_cmd_apply)

    pp = sub.add_parser("add-person", help="add someone else who applies from this Mac")
    pp.add_argument("name")
    pp.set_defaults(func=_cmd_add_person)

    pl2 = sub.add_parser("people", help="list profiles")
    pl2.set_defaults(func=_cmd_people)

    args = p.parse_args(argv)
    args.db = os.path.expanduser(args.db)
    args.func(args)


if __name__ == "__main__":
    main()
