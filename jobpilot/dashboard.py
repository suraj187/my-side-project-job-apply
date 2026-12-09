"""Local dashboard: the apply queue for everyone who applies from this Mac.

  python -m jobpilot.cli --db ~/.jobpilot.db dashboard      # http://127.0.0.1:8765

Flow per job:  New -> Approve -> (per person) Tailor -> Apply as <name>
               -> Applied -> Interview / Offer / Rejected    (or Skip the job)

Triage (Approve/Skip) is shared; each person's tailored resume and application
status are their own, so "Suraj applied" still lets Mamata apply.

Only listens on 127.0.0.1. Every POST carries a per-process token, and requests
whose Host isn't localhost are refused, so other websites can't drive it.
"""

from __future__ import annotations

import logging
import os
import secrets
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import (Flask, abort, flash, redirect, render_template_string, request,
                   send_file, url_for)
from markupsafe import escape

from .db import APP_STATUSES, DB, STATUSES
from .profiles import get_person, list_people, owns, profile_root
from .tailor import TailorError, job_dir, tailor_job_in_db

log = logging.getLogger("jobpilot.dashboard")

_TABS = ("new", "approved", "applied", "interview", "offer", "rejected", "skipped")
_JOB_NEXT = {   # shared triage buttons: status -> [(label, new status)]
    "new": [("Approve", "approved"), ("Skip", "skipped")],
    "approved": [("Skip job", "skipped")],
    "skipped": [("Back to new", "new")],
}
_APP_NEXT = {   # per-person buttons
    "applied": [("Interview", "interview"), ("Rejected", "rejected")],
    "interview": [("Offer", "offer"), ("Rejected", "rejected")],
    "rejected": [("Undo", "applied")],
    "offer": [],
}
_APP_BADGE = {"applied": "ok", "interview": "ok", "offer": "ok", "rejected": "bad"}

_BASE = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{% if refresh %}<meta http-equiv="refresh" content="{{ refresh }}">{% endif %}
<title>JobPilot{% if title %} · {{ title }}{% endif %}</title>
<style>
:root{--bg:#fff;--fg:#1f2328;--mut:#57606a;--line:#d0d7de;--card:#f6f8fa;--acc:#0969da;
      --ok:#1a7f37;--warn:#9a6700;--bad:#cf222e;--btn:#f6f8fa}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--mut:#8b949e;--line:#30363d;
      --card:#161b22;--acc:#4493f8;--ok:#3fb950;--warn:#d29922;--bad:#f85149;--btn:#21262d}}
*{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--fg);
  font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
a{color:var(--acc);text-decoration:none} a:hover{text-decoration:underline}
header{display:flex;gap:16px;align-items:center;padding:12px 20px;border-bottom:1px solid var(--line);flex-wrap:wrap}
header b{font-size:16px} .stat{color:var(--mut)}
main{padding:16px 20px;max-width:1320px;margin:0 auto}
.tabs{display:flex;gap:4px;flex-wrap:wrap;margin-bottom:14px}
.tabs a{padding:6px 12px;border:1px solid var(--line);border-radius:20px;color:var(--fg)}
.tabs a.on{background:var(--fg);color:var(--bg);border-color:var(--fg)}
table{width:100%;border-collapse:collapse} th,td{text-align:left;padding:8px 6px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mut);font-weight:600;font-size:12px}
.b{display:inline-block;padding:1px 8px;border-radius:20px;font-size:12px;border:1px solid var(--line);white-space:nowrap}
.ok{color:var(--ok);border-color:var(--ok)} .warn{color:var(--warn);border-color:var(--warn)} .bad{color:var(--bad);border-color:var(--bad)}
.mut{color:var(--mut)} .score{font-weight:700}
form.i{display:inline} button{font-family:inherit;font-weight:600;font-size:12px;padding:5px 10px;border-radius:6px;border:1px solid var(--line);
  background:var(--btn);color:var(--fg);cursor:pointer;margin:1px} button.go{background:#1f883d;color:#fff;border-color:#1f883d}
.who{display:flex;gap:6px;align-items:center;flex-wrap:wrap;padding:3px 0}
.who+.who{border-top:1px dashed var(--line)} .who .n{font-weight:700;min-width:64px}
.flash{padding:10px 12px;border:1px solid var(--line);background:var(--card);border-radius:8px;margin-bottom:12px}
.card{border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:14px;background:var(--card)}
pre.desc{white-space:pre-wrap;font-family:inherit;font-size:13px;line-height:1.5;max-height:520px;overflow:auto;margin:0}
textarea{width:100%;min-height:80px;background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:8px;font:inherit}
.grid{display:grid;grid-template-columns:2fr 1fr;gap:16px} @media (max-width:900px){.grid{grid-template-columns:1fr}}
.empty{padding:40px;text-align:center;color:var(--mut)}
</style></head><body>
<header><b>JobPilot</b>
  <span class="stat">Applied this week: <b>{{ week }}</b></span>
  <span class="stat">Approved, waiting: <b>{{ counts.approved }}</b></span>
  <span class="stat">New: <b>{{ counts.new }}</b></span></header>
<main>
{% if not people %}<div class="flash">No profile yet. Create <code>{{ root }}/answers.yaml</code>
 (copy <code>config/answers.example.yaml</code>) to tailor and apply.</div>{% endif %}
{% with msgs = get_flashed_messages() %}{% for m in msgs %}<div class="flash">{{ m }}</div>{% endfor %}{% endwith %}
{{ body|safe }}
</main></body></html>"""

_QUEUE = r"""
<div class="tabs">{% for t in tabs %}<a href="{{ url_for('queue', status=t) }}" class="{{ 'on' if t == status }}">{{ t|capitalize }} ({{ counts[t] }})</a>{% endfor %}</div>
{% if not rows %}<div class="empty">Nothing here.{% if status == 'new' %} New matches arrive with each scheduled run.{% endif %}</div>{% else %}
<table><thead><tr><th>Score</th><th>Role</th><th>Employer</th><th>Remote</th><th>Salary</th><th>Found</th><th style="min-width:360px">Actions</th></tr></thead><tbody>
{% for r in rows %}<tr>
 <td><span class="score">{{ r.score }}</span><br><span class="mut">T{{ r.tier or 2 }}</span></td>
 <td><a href="{{ url_for('job', key=r.dedup_key) }}"><b>{{ r.title }}</b></a><br>
   <span class="mut">{{ r.company }} · {{ r.publisher or r.source }}{% if r.ats and r.ats != 'other' %} · {{ r.ats }}{% endif %}</span>
   {% for f in (r.flags or '').split(',') if f %}<span class="b warn">{{ f }}</span> {% endfor %}</td>
 <td>{{ emp(r)|safe }}</td><td>{{ rem(r)|safe }}</td>
 <td>{{ r.salary or r.comp or '' }}</td><td class="mut">{{ ago(r.first_seen) }}</td>
 <td>{{ actions(r)|safe }}</td></tr>{% endfor %}
</tbody></table>{% endif %}"""

_JOB = r"""
<p><a href="{{ url_for('queue', status=back_tab) }}">← {{ back_tab|capitalize }}</a></p>
<h2 style="margin:0">{{ r.title }}</h2>
<p class="mut">{{ r.company }} · {{ r.location or 'location n/a' }} · {{ r.publisher or r.source }}
 · score <b>{{ r.score }}</b> · {{ r.status }}</p>
<p>{{ emp(r)|safe }} {{ rem(r)|safe }} {% if r.salary or r.comp %}<span class="b">{{ r.salary or r.comp }}</span>{% endif %}
 {% if r.ats %}<span class="b">applies via {{ r.ats }}</span>{% endif %}
 {% if r.link_ok == 0 %}<span class="b bad">link: {{ r.link_note }}</span>{% endif %}</p>
<p>{% if (r.url or '').startswith(('https://', 'http://')) %}<a href="{{ r.url }}" target="_blank" rel="noopener noreferrer">Open posting ↗</a>{% endif %}</p>
<div class="card">{{ actions(r, detail=True)|safe }}</div>
<div class="grid"><div>
 <div class="card"><b>Job description</b><pre class="desc">{{ r.description or 'No description saved — open the posting.' }}</pre></div>
</div><div>
 {% for p, review in reviews %}<div class="card"><b>{{ p.name }}'s tailored resume — what to check</b>
  <pre class="desc" style="margin-top:8px;max-height:260px">{{ review }}</pre></div>{% endfor %}
 <div class="card"><b>Employer</b><p class="mut">{{ r.employer_reason or 'not verified yet' }}</p>
  <form class="i" method="post" action="{{ url_for('company') }}"><input type="hidden" name="t" value="{{ token }}">
   <input type="hidden" name="company" value="{{ r.company }}"><input type="hidden" name="back" value="{{ r.dedup_key }}">
   <button name="verdict" value="direct">Direct employer</button>
   <button name="verdict" value="consultancy">Consultancy — hide this company</button></form></div>
 <div class="card"><b>Notes</b><form method="post" action="{{ url_for('notes', key=r.dedup_key) }}">
  <input type="hidden" name="t" value="{{ token }}"><textarea name="notes">{{ r.notes or '' }}</textarea>
  <button>Save notes</button></form></div>
</div></div>"""

_EMP = {"direct": ("Direct", "ok"), "consultancy": ("Consultancy", "bad")}
_REM = {"remote": ("Remote ✓", "ok"), "hybrid": ("Hybrid", "warn"), "onsite": ("On-site", "bad")}


def _ago(iso: str) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso[:10]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    s = (datetime.now(timezone.utc) - dt).total_seconds()
    if s < 3600:
        return f"{max(1, int(s // 60))}m ago"
    if s < 86400:
        return f"{int(s // 3600)}h ago"
    return f"{int(s // 86400)}d ago"


def create_app(db_path: str) -> Flask:
    app = Flask(__name__)
    app.secret_key = secrets.token_hex(16)
    token = secrets.token_urlsafe(24)
    applying: dict[tuple[str, str], subprocess.Popen] = {}

    # A tailoring run interrupted by a restart would look "running" forever.
    with _db(db_path) as db:
        db.reset_running_tailors()

    @app.before_request
    def _guard():
        host = (request.host or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            abort(403)
        if request.method == "POST" and request.form.get("t") != token:
            abort(403)

    def _person(slug):
        try:
            return get_person(slug)
        except ValueError:
            abort(400)

    # These helpers return HTML; every value that can come from a job posting
    # goes through escape(), since postings are untrusted web content.
    def btn(key, label, endpoint, cls="", **fields):
        hidden = "".join(f'<input type="hidden" name="{escape(k)}" value="{escape(v)}">'
                         for k, v in fields.items())
        return (f'<form class="i" method="post" action="{escape(url_for(endpoint, key=key))}">'
                f'<input type="hidden" name="t" value="{token}">{hidden}'
                f'<button class="{escape(cls)}">{escape(label)}</button></form>')

    def resume_bits(key, p, a, detail):
        st = (a["tailor_state"] if a else "") or ""
        note = (a["tailor_note"] if a else "") or ""
        if st == "running":
            return '<span class="b warn">tailoring…</span>'
        if st == "error":
            return (f'<span class="b bad" title="{escape(note)}">tailor failed</span>'
                    + (f' <span class="mut">{escape(note)}</span>' if detail else ""))
        if a and a["resume_path"]:
            link = (f'<a href="{escape(url_for("resume", key=key, person=p.slug))}" '
                    f'target="_blank">tailored resume ↗</a>')
            warn = (f' <span class="b warn" title="{escape(note)}">check</span>'
                    if note.startswith("Check:") else "")
            return link + warn
        return '<span class="mut">base resume</span>'

    def person_line(r, p, a, detail):
        key = r["dedup_key"]
        st = (a["status"] if a else "") or ""
        parts = [f'<span class="n">{escape(p.name)}</span>']
        if st:
            when = f" {_ago(a['applied_at'])}" if st == "applied" and a["applied_at"] else ""
            parts.append(f'<span class="b {_APP_BADGE.get(st, "")}">{escape(st)}{when}</span>')
            for label, new in _APP_NEXT.get(st, []):
                parts.append(btn(key, label, "app_status", person=p.slug, status=new))
        else:
            parts.append(resume_bits(key, p, a, detail))
            if not (a and a["tailor_state"] == "running"):
                parts.append(btn(key, "Re-tailor" if a and a["resume_path"] else "Tailor",
                                 "tailor", person=p.slug))
            parts.append(btn(key, f"Apply as {p.name} ↗", "apply", cls="go", person=p.slug))
            parts.append(btn(key, "Mark applied", "app_status", person=p.slug, status="applied"))
        return '<div class="who">' + " ".join(parts) + "</div>"

    def actions(r, detail=False):
        key = r["dedup_key"]
        st = r["status"] or "new"
        out = [" ".join(btn(key, label, "status", status=new)
                        for label, new in _JOB_NEXT.get(st, []))]
        with _db(db_path) as db:
            apps = db.apps(key)
        if st == "approved" or apps:
            for p in list_people():
                out.append(person_line(r, p, apps.get(p.slug), detail))
        return "".join(out)

    def emp(r):
        label, cls = _EMP.get(r["employer_type"] or "", ("Unverified", "mut"))
        return f'<span class="b {cls}" title="{escape(r["employer_reason"] or "")}">{label}</span>'

    def rem(r):
        rv = r["remote_verified"] or ("remote" if r["workplace"] == "remote" else "")
        label, cls = _REM.get(rv, ("Unconfirmed", "warn"))
        return f'<span class="b {cls}">{label}</span>'

    def page(body_tpl, title="", refresh=None, **ctx):
        people = list_people()
        with _db(db_path) as db:
            counts = db.tab_counts(len(people))
            by = db.applied_since_by_person(
                (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds"))
        week = " · ".join(f"{p.name} {by.get(p.slug, 0)}" for p in people) or "0"
        helpers = dict(ago=_ago, emp=emp, rem=rem, actions=actions, token=token,
                       tabs=_TABS, counts=counts)
        body = render_template_string(body_tpl, **helpers, **ctx)
        return render_template_string(_BASE, body=body, title=title, refresh=refresh,
                                      counts=counts, week=week, people=people,
                                      root=profile_root())

    def _running(keys):
        with _db(db_path) as db:
            return any((a["tailor_state"] or "") == "running"
                       for k in keys for a in db.apps(k).values())

    @app.get("/")
    def index():
        return redirect(url_for("queue", status="new"))

    @app.get("/queue")
    def queue():
        status = request.args.get("status", "new")
        if status not in STATUSES:
            abort(404)
        with _db(db_path) as db:
            rows = db.jobs_for_tab(status, len(list_people()))
        refresh = 5 if _running([r["dedup_key"] for r in rows]) else None
        return page(_QUEUE, title=status.capitalize(), refresh=refresh,
                    rows=rows, status=status)

    def _row(key):
        with _db(db_path) as db:
            r = db.get(key)
        if r is None:
            abort(404)
        return r

    @app.get("/job/<key>")
    def job(key):
        r = _row(key)
        with _db(db_path) as db:
            apps = db.apps(key)
        reviews = []
        for p in list_people():
            a = apps.get(p.slug)
            rp = job_dir(key, p.dir) / "review.txt"
            if a and a["resume_path"] and rp.exists():
                reviews.append((p, rp.read_text(encoding="utf-8")[:4000]))
        back_tab = r["status"] if r["status"] in ("new", "approved", "skipped") else "applied"
        return page(_JOB, title=r["title"], refresh=5 if _running([key]) else None,
                    r=r, reviews=reviews, back_tab=back_tab)

    def _back(key):
        nxt = request.referrer or ""
        return redirect(nxt if nxt.startswith(request.host_url) else url_for("job", key=key))

    @app.post("/job/<key>/status")
    def status(key):
        new = request.form.get("status", "")
        if new not in ("new", "approved", "skipped"):
            abort(400)
        _row(key)
        with _db(db_path) as db:
            db.set_status(key, new)
        return _back(key)

    @app.post("/job/<key>/app")
    def app_status(key):
        p = _person(request.form.get("person"))
        new = request.form.get("status", "")
        if new not in APP_STATUSES:
            abort(400)
        _row(key)
        with _db(db_path) as db:
            db.set_app_status(key, p.slug, new)
        return _back(key)

    @app.post("/job/<key>/notes")
    def notes(key):
        _row(key)
        with _db(db_path) as db:
            db.update_fields(key, notes=request.form.get("notes", "")[:5000])
        flash("Notes saved.")
        return redirect(url_for("job", key=key))

    @app.post("/job/<key>/tailor")
    def tailor(key):
        p = _person(request.form.get("person"))
        _row(key)
        with _db(db_path) as db:
            a = db.app(key, p.slug)
            if a is not None and a["tailor_state"] == "running":
                return _back(key)
            db.update_app(key, p.slug, tailor_state="running", tailor_note="")

        def work():
            try:
                tailor_job_in_db(db_path, key, p)
            except TailorError as exc:
                log.warning("tailor failed: %s", exc)
            except Exception as exc:
                log.exception("tailor crashed")
                with _db(db_path) as db:
                    db.update_app(key, p.slug, tailor_state="error", tailor_note=str(exc)[:500])

        threading.Thread(target=work, daemon=True).start()
        flash(f"Tailoring {p.name}'s resume with Claude (your Pro plan)… this page "
              "refreshes when it's done.")
        return _back(key)

    @app.post("/job/<key>/apply")
    def apply(key):
        p = _person(request.form.get("person"))
        _row(key)
        proc = applying.get((key, p.slug))
        if proc is not None and proc.poll() is None:
            flash(f"{p.name}'s browser window for this job is already open.")
            return _back(key)
        cmd = [sys.executable, "-m", "jobpilot.cli", "--db", db_path, "apply", key,
               "--as", p.slug]
        applying[(key, p.slug)] = subprocess.Popen(
            cmd, cwd=str(Path(__file__).resolve().parent.parent))
        flash(f"Browser opening as {p.name}. Click Fill on each form page, review, "
              "Submit yourself, then click “I submitted it” and refresh this page.")
        return _back(key)

    @app.get("/job/<key>/resume/<person>")
    def resume(key, person):
        p = _person(person)
        _row(key)
        with _db(db_path) as db:
            a = db.app(key, p.slug)
        if a is None or not a["resume_path"]:
            abort(404)
        path = Path(a["resume_path"])
        if not path.exists() or not owns(p, path):
            abort(404)
        return send_file(path.resolve())

    @app.post("/company")
    def company():
        name = request.form.get("company", "")
        verdict = request.form.get("verdict", "")
        if not name or verdict not in ("direct", "consultancy"):
            abort(400)
        with _db(db_path) as db:
            db.set_company_verdict(name, verdict, "marked by you", source="user")
        flash(f"{name}: marked {verdict}." + (" Its open jobs moved to Skipped and future "
                                               "ones are dropped." if verdict == "consultancy" else ""))
        back = request.form.get("back", "")
        return redirect(url_for("job", key=back)) if back else redirect(url_for("index"))

    return app


class _db:
    """`with _db(path) as db:` — open a DB for one request, always close it."""

    def __init__(self, path):
        self.path = path

    def __enter__(self) -> DB:
        self.db = DB(self.path)
        return self.db

    def __exit__(self, *exc):
        self.db.close()


def serve(db_path: str, port: int = 8765) -> None:
    app = create_app(os.path.abspath(os.path.expanduser(db_path)))
    print(f"JobPilot dashboard: http://127.0.0.1:{port}")
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
