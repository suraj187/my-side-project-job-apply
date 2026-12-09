"""Local dashboard: your apply queue.

  python -m jobpilot.cli --db ~/.jobpilot.db dashboard      # http://127.0.0.1:8765

Flow per job:  New -> Approve -> Tailor resume -> Apply (browser fills, you submit)
               -> Applied -> Interview / Offer / Rejected      (or Skip at any point)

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

from .db import DB, STATUSES
from .tailor import TailorError, job_dir, profile_dir, tailor_job_in_db

log = logging.getLogger("jobpilot.dashboard")

_TABS = ("new", "approved", "applied", "interview", "offer", "rejected", "skipped")
_NEXT = {   # status -> buttons offered (label, new status)
    "new": [("Approve", "approved"), ("Skip", "skipped")],
    "approved": [("Mark applied", "applied"), ("Skip", "skipped")],
    "applied": [("Interview", "interview"), ("Rejected", "rejected")],
    "interview": [("Offer", "offer"), ("Rejected", "rejected")],
    "offer": [],
    "rejected": [("Back to applied", "applied")],
    "skipped": [("Back to new", "new")],
}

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
main{padding:16px 20px;max-width:1280px;margin:0 auto}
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
{% with msgs = get_flashed_messages() %}{% for m in msgs %}<div class="flash">{{ m }}</div>{% endfor %}{% endwith %}
{{ body|safe }}
</main></body></html>"""

_QUEUE = r"""
<div class="tabs">{% for t in tabs %}<a href="{{ url_for('queue', status=t) }}" class="{{ 'on' if t == status }}">{{ t|capitalize }} ({{ counts[t] }})</a>{% endfor %}</div>
{% if not rows %}<div class="empty">Nothing here.{% if status == 'new' %} New matches arrive with each scheduled run.{% endif %}</div>{% else %}
<table><thead><tr><th>Score</th><th>Role</th><th>Employer</th><th>Remote</th><th>Salary</th><th>Found</th><th>Resume</th><th></th></tr></thead><tbody>
{% for r in rows %}<tr>
 <td><span class="score">{{ r.score }}</span><br><span class="mut">T{{ r.tier or 2 }}</span></td>
 <td><a href="{{ url_for('job', key=r.dedup_key) }}"><b>{{ r.title }}</b></a><br>
   <span class="mut">{{ r.company }} · {{ r.publisher or r.source }}{% if r.ats and r.ats != 'other' %} · {{ r.ats }}{% endif %}</span>
   {% for f in (r.flags or '').split(',') if f %}<span class="b warn">{{ f }}</span> {% endfor %}</td>
 <td>{{ emp(r)|safe }}</td><td>{{ rem(r)|safe }}</td>
 <td>{{ r.salary or r.comp or '' }}</td><td class="mut">{{ ago(r.first_seen) }}</td>
 <td>{{ res(r)|safe }}</td>
 <td>{{ actions(r)|safe }}</td></tr>{% endfor %}
</tbody></table>{% endif %}"""

_JOB = r"""
<p><a href="{{ url_for('queue', status=r.status or 'new') }}">← {{ (r.status or 'new')|capitalize }}</a></p>
<h2 style="margin:0">{{ r.title }}</h2>
<p class="mut">{{ r.company }} · {{ r.location or 'location n/a' }} · {{ r.publisher or r.source }}
 · score <b>{{ r.score }}</b> · status <b>{{ r.status }}</b>{% if r.applied_at %} · applied {{ ago(r.applied_at) }}{% endif %}</p>
<p>{{ emp(r)|safe }} {{ rem(r)|safe }} {% if r.salary or r.comp %}<span class="b">{{ r.salary or r.comp }}</span>{% endif %}
 {% if r.ats %}<span class="b">applies via {{ r.ats }}</span>{% endif %}
 {% if r.link_ok == 0 %}<span class="b bad">link: {{ r.link_note }}</span>{% endif %}</p>
<p>{% if (r.url or '').startswith(('https://', 'http://')) %}<a href="{{ r.url }}" target="_blank" rel="noopener noreferrer">Open posting ↗</a>{% endif %} &nbsp; {{ actions(r, detail=True)|safe }}</p>
<div class="grid"><div>
 <div class="card"><b>Job description</b><pre class="desc">{{ r.description or 'No description saved — open the posting.' }}</pre></div>
</div><div>
 <div class="card"><b>Resume</b><br>{{ res(r, detail=True)|safe }}
  {% if review %}<pre class="desc" style="margin-top:8px;max-height:260px">{{ review }}</pre>{% endif %}</div>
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
    applying: dict[str, subprocess.Popen] = {}

    # A tailoring run interrupted by a restart would look "running" forever.
    with _db(db_path) as db:
        db.conn.execute("UPDATE jobs SET tailor_state='error', tailor_note="
                        "'interrupted — click Tailor again' WHERE tailor_state='running'")
        db.conn.commit()

    @app.before_request
    def _guard():
        host = (request.host or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            abort(403)
        if request.method == "POST" and request.form.get("t") != token:
            abort(403)

    # These helpers return HTML; every value that can come from a job posting
    # goes through escape(), since postings are untrusted web content.
    def btn(key, label, endpoint, cls="", **fields):
        hidden = "".join(f'<input type="hidden" name="{escape(k)}" value="{escape(v)}">'
                         for k, v in fields.items())
        return (f'<form class="i" method="post" action="{escape(url_for(endpoint, key=key))}">'
                f'<input type="hidden" name="t" value="{token}">{hidden}'
                f'<button class="{escape(cls)}">{escape(label)}</button></form>')

    def actions(r, detail=False):
        out = []
        st = r["status"] or "new"
        if st == "approved":
            if r["tailor_state"] != "running":
                out.append(btn(r["dedup_key"], "Re-tailor" if r["resume_path"] else "Tailor resume",
                               "tailor"))
            out.append(btn(r["dedup_key"], "Apply ↗", "apply", cls="go"))
        for label, new in _NEXT.get(st, []):
            out.append(btn(r["dedup_key"], label, "status", status=new))
        return " ".join(out)

    def emp(r):
        label, cls = _EMP.get(r["employer_type"] or "", ("Unverified", "mut"))
        return f'<span class="b {cls}" title="{escape(r["employer_reason"] or "")}">{label}</span>'

    def rem(r):
        rv = r["remote_verified"] or ("remote" if r["workplace"] == "remote" else "")
        label, cls = _REM.get(rv, ("Unconfirmed", "warn"))
        return f'<span class="b {cls}">{label}</span>'

    def res(r, detail=False):
        st = r["tailor_state"] or ""
        if st == "running":
            return '<span class="b warn">tailoring…</span>'
        note = r["tailor_note"] or ""
        if st == "error":
            return f'<span class="b bad" title="{escape(note)}">failed</span>' + \
                (f'<p class="mut">{escape(note)}</p>' if detail else "")
        if r["resume_path"]:
            link = (f'<a href="{escape(url_for("resume", key=r["dedup_key"]))}" '
                    f'target="_blank">tailored ↗</a>')
            warn = ' <span class="b warn">check</span>' if note.startswith("Check:") else ""
            return link + warn + (f'<p class="mut">{escape(note)}</p>' if detail and note else "")
        return '<span class="mut">base</span>'

    def page(body_tpl, title="", refresh=None, **ctx):
        with _db(db_path) as db:
            counts = db.counts()
            week = db.applied_since(
                (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds"))
        helpers = dict(ago=_ago, emp=emp, rem=rem, res=res, actions=actions, token=token,
                       tabs=_TABS, counts=counts)
        body = render_template_string(body_tpl, **helpers, **ctx)
        return render_template_string(_BASE, body=body, title=title, refresh=refresh,
                                      counts=counts, week=week)

    @app.get("/")
    def index():
        return redirect(url_for("queue", status="new"))

    @app.get("/queue")
    def queue():
        status = request.args.get("status", "new")
        if status not in STATUSES:
            abort(404)
        with _db(db_path) as db:
            rows = db.list_jobs(status)
        running = any((r["tailor_state"] or "") == "running" for r in rows)
        return page(_QUEUE, title=status.capitalize(), refresh=5 if running else None,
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
        review = ""
        rp = job_dir(key) / "review.txt"
        if r["resume_path"] and rp.exists():
            review = rp.read_text(encoding="utf-8")[:4000]
        return page(_JOB, title=r["title"], refresh=5 if r["tailor_state"] == "running" else None,
                    r=r, review=review)

    def _back(key):
        nxt = request.referrer or ""
        return redirect(nxt if nxt.startswith(request.host_url) else url_for("job", key=key))

    @app.post("/job/<key>/status")
    def status(key):
        new = request.form.get("status", "")
        if new not in STATUSES:
            abort(400)
        _row(key)
        with _db(db_path) as db:
            db.set_status(key, new)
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
        r = _row(key)
        if r["tailor_state"] == "running":
            return _back(key)
        with _db(db_path) as db:
            db.update_fields(key, tailor_state="running", tailor_note="")

        def work():
            try:
                tailor_job_in_db(db_path, key)
            except TailorError as exc:
                log.warning("tailor failed: %s", exc)
            except Exception as exc:
                log.exception("tailor crashed")
                with _db(db_path) as db:
                    db.update_fields(key, tailor_state="error", tailor_note=str(exc)[:500])

        threading.Thread(target=work, daemon=True).start()
        flash("Tailoring with Claude (your Pro plan)… this page refreshes when it's done.")
        return _back(key)

    @app.post("/job/<key>/apply")
    def apply(key):
        _row(key)
        proc = applying.get(key)
        if proc is not None and proc.poll() is None:
            flash("That application's browser window is already open.")
            return _back(key)
        cmd = [sys.executable, "-m", "jobpilot.cli", "--db", db_path, "apply", key]
        applying[key] = subprocess.Popen(cmd, cwd=str(Path(__file__).resolve().parent.parent))
        flash("Browser opening. Click Fill on each form page, review, Submit yourself, "
              "then click “I submitted it” and refresh this page.")
        return _back(key)

    @app.get("/job/<key>/resume")
    def resume(key):
        r = _row(key)
        p = Path(r["resume_path"] or "").resolve()
        root = profile_dir().resolve()
        if not r["resume_path"] or root not in p.parents or not p.exists():
            abort(404)
        return send_file(p)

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
