"""Local dashboard: the apply queue for everyone who applies from this Mac.

  python -m jobpilot.cli --db ~/.jobpilot.db dashboard      # http://127.0.0.1:8765

Flow per job:  New -> Approve -> (per person) Tailor -> Apply as <name>
               -> Applied -> Interview / Offer / Rejected    (or Skip the job)

Triage (Approve/Skip) is shared; each person's tailored resume, match rating and
application status are their own, so "Suraj applied" still lets Mamata apply.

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
from typing import Optional

from flask import (Flask, abort, flash, redirect, render_template_string, request,
                   send_file, url_for)
from markupsafe import escape

from .db import APP_STATUSES, DB, STATUSES
from .match import match, resume_skills
from .profiles import get_person, list_people, owns, profile_root
from .tailor import TailorError, base_resume_path, job_dir, tailor_job_in_db

log = logging.getLogger("jobpilot.dashboard")

_TABS = ("new", "approved", "applied", "interview", "offer", "rejected", "skipped")
_SORTS = {"newest": "Newest", "match": "Best match", "source": "LinkedIn / Indeed first"}
_JOB_NEXT = {   # shared triage buttons: status -> [(label, new status, style)]
    "new": [("Approve", "approved", "dark"), ("Skip", "skipped", "")],
    "approved": [("Skip job", "skipped", "")],
    "skipped": [("Back to new", "new", "")],
}
_APP_NEXT = {   # per-person buttons
    "applied": [("Interview", "interview"), ("Rejected", "rejected")],
    "interview": [("Offer", "offer"), ("Rejected", "rejected")],
    "rejected": [("Undo", "applied")],
    "offer": [],
}

_BASE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{% if refresh %}<meta http-equiv="refresh" content="{{ refresh }}">{% endif %}
<title>JobPilot{% if title %} · {{ title }}{% endif %}</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Schibsted+Grotesk:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<style>
/* VOICE  work: a planning office's ledger of open roles
   IDEA   a ruled register; each role is an entry, the verdict sits in the margin
   PICTURE the ruled job table itself, match rating set large in the right margin
   COLOUR stone ground, black ink, white panels, brick for the one action that matters
   TYPE   Schibsted Grotesk 700 for titles and figures, 400/500 for text
   LAYOUT laptop: header figures right, tabs, toolbar, the register; phone: entries stack */
:root{--bg:#e7e4df;--panel:#fff;--ink:#141312;--mut:#5f5a54;--rule:#d6d1ca;--soft:#f3f1ed;
      --brick:#c8371e;--brick-ink:#fff;--ok:#2d7a4b;--warn:#9a6200;--bad:#c8371e}
@media (prefers-color-scheme:dark){:root{--bg:#171513;--panel:#201d1a;--ink:#ece9e4;--mut:#a39c94;
      --rule:#35312c;--soft:#2a2622;--brick:#e0533a;--ok:#5fbf86;--warn:#d9a441;--bad:#ff7a63}}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 "Schibsted Grotesk",-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;overflow-x:clip}
a{color:inherit;text-decoration-color:var(--rule);text-underline-offset:3px}
a:hover{text-decoration-color:var(--ink)}
.wrap{max-width:1240px;margin:0 auto;padding-left:max(4vw,16px);padding-right:max(4vw,16px)}
header.top{padding-block:28px 18px;display:flex;flex-wrap:wrap;gap:20px 40px;align-items:flex-end;justify-content:space-between}
header.top h1{margin:0;font-size:34px;line-height:1.05;letter-spacing:-.02em;font-weight:800}
header.top p{margin:4px 0 0;color:var(--mut)}
.figs{display:flex;gap:28px;flex-wrap:wrap}
.fig{display:flex;flex-direction:column}
.fig b{font-size:28px;font-weight:700;letter-spacing:-.02em;line-height:1.1;font-variant-numeric:tabular-nums}
.fig span{color:var(--mut);font-size:13px}
nav.tabs{display:flex;gap:2px;flex-wrap:wrap;border-bottom:1px solid var(--rule);margin-top:8px}
nav.tabs a{padding:10px 14px;text-decoration:none;color:var(--mut);border-bottom:2px solid transparent;margin-bottom:-1px;font-weight:500}
nav.tabs a.on{color:var(--ink);border-color:var(--ink);font-weight:700}
nav.tabs a i{font-style:normal;font-variant-numeric:tabular-nums;color:var(--mut);margin-left:4px;font-weight:500}
.bar{display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center;padding-block:14px}
.seg{display:inline-flex;border:1px solid var(--rule);border-radius:8px;overflow:hidden;background:var(--panel)}
.seg a{padding:7px 12px;text-decoration:none;color:var(--mut);font-size:14px}
.seg a.on{background:var(--ink);color:var(--bg);font-weight:600}
.chk{display:inline-flex;gap:6px;align-items:center;font-size:14px;color:var(--mut);cursor:pointer}
.chk input{width:16px;height:16px;accent-color:var(--ink)}
.search{margin-left:auto;flex:1 1 220px;max-width:320px;font:inherit;font-size:16px;padding:8px 12px;border:1px solid var(--rule);border-radius:8px;background:var(--panel);color:var(--ink)}
.register{background:var(--panel);border:1px solid var(--rule);border-radius:12px;margin-bottom:40px}
.entry{display:grid;grid-template-columns:minmax(0,1fr) 190px;gap:18px 28px;padding:20px 22px;border-top:1px solid var(--rule)}
.entry:first-child{border-top:0}
.entry h2{margin:0;font-size:19px;line-height:1.25;letter-spacing:-.01em;font-weight:700}
.entry h2 a{text-decoration:none}.entry h2 a:hover{text-decoration:underline}
.co{margin:3px 0 0;font-size:15px}.co b{font-weight:600}
dl.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:6px 18px;margin:12px 0 0}
dl.facts div{display:flex;flex-direction:column}
dl.facts dt{color:var(--mut);font-size:13px}
dl.facts dd{margin:0;font-weight:500}
.tags{display:flex;flex-wrap:wrap;gap:6px;margin-top:12px}
.tag{font-size:13px;padding:2px 9px;border-radius:6px;background:var(--soft);white-space:nowrap}
.tag.ok{color:var(--ok)}.tag.warn{color:var(--warn)}.tag.bad{color:var(--bad)}
.skills{margin:12px 0 0;font-size:14px;color:var(--mut)}
.skills b{color:var(--ink);font-weight:600}
.snip{margin:10px 0 0;color:var(--mut);font-size:14px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.margin{border-left:1px solid var(--rule);padding-left:22px;display:flex;flex-direction:column;gap:10px}
.verdict .pct{font-size:40px;font-weight:800;line-height:1;letter-spacing:-.03em;font-variant-numeric:tabular-nums}
.verdict .lbl{font-size:13px;color:var(--mut);margin-top:4px}
.meter{height:6px;border-radius:3px;background:var(--soft);overflow:hidden;margin-top:8px}
.meter i{display:block;height:100%;background:var(--ink)}
.band-ok .pct{color:var(--ok)}.band-ok .meter i{background:var(--ok)}
.band-mid .pct{color:var(--warn)}.band-mid .meter i{background:var(--warn)}
.band-low .pct{color:var(--bad)}.band-low .meter i{background:var(--bad)}
.band-none .pct{color:var(--mut);font-size:22px}
.other{font-size:13px;color:var(--mut)}.other b{color:var(--ink);font-variant-numeric:tabular-nums}
.acts{display:flex;flex-wrap:wrap;gap:6px}
form.i{display:inline}
button{font:inherit;font-size:14px;font-weight:600;min-height:36px;padding:6px 14px;border-radius:8px;border:1px solid var(--rule);background:var(--panel);color:var(--ink);cursor:pointer}
button:hover{border-color:var(--ink)}
button:focus-visible,a:focus-visible,input:focus-visible{outline:2px solid var(--brick);outline-offset:2px}
button.dark{background:var(--ink);color:var(--bg);border-color:var(--ink)}
button.go{background:var(--brick);color:var(--brick-ink);border-color:var(--brick)}
.people{grid-column:1/-1;border-top:1px dashed var(--rule);padding-top:12px;display:flex;flex-direction:column;gap:10px}
.who{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center}
.who .n{font-weight:700;min-width:72px}
.who .st{font-size:14px;color:var(--mut)}
.who .st.ok{color:var(--ok);font-weight:600}.who .st.bad{color:var(--bad);font-weight:600}
.flash{padding:12px 16px;border:1px solid var(--rule);background:var(--panel);border-radius:10px;margin:14px 0}
.empty{padding:56px 20px;text-align:center;color:var(--mut)}
.empty b{display:block;color:var(--ink);font-size:18px;margin-bottom:6px}
/* job page */
.jhead{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:20px 40px;align-items:end;padding-block:24px 18px;border-bottom:1px solid var(--rule)}
.jhead h1{margin:0;font-size:clamp(28px,4vw,40px);line-height:1.08;letter-spacing:-.02em;font-weight:800}
.jhead .co{font-size:17px;margin-top:8px}
.cols{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(0,1fr);gap:22px;padding-block:22px 48px}
.panel{background:var(--panel);border:1px solid var(--rule);border-radius:12px;padding:18px 20px;margin-bottom:18px}
.panel h3{margin:0 0 12px;font-size:16px;font-weight:700}
table.facts{width:100%;border-collapse:collapse}
table.facts th{width:38%;text-align:left;color:var(--mut);font-weight:400;padding:8px 10px 8px 0;border-top:1px solid var(--rule);vertical-align:top}
table.facts td{padding:8px 0;border-top:1px solid var(--rule);font-weight:500;overflow-wrap:anywhere}
table.facts tr:first-child th,table.facts tr:first-child td{border-top:0}
.desc{white-space:pre-wrap;font-size:15px;line-height:1.6;max-height:70vh;overflow:auto}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
.chip{font-size:13px;padding:2px 9px;border-radius:6px;background:var(--soft)}
.chip.miss{background:transparent;border:1px solid var(--bad);color:var(--bad)}
pre.review{white-space:pre-wrap;font:inherit;font-size:13px;color:var(--mut);margin:8px 0 0;max-height:240px;overflow:auto}
textarea{width:100%;min-height:90px;font:inherit;font-size:16px;background:var(--bg);color:var(--ink);border:1px solid var(--rule);border-radius:8px;padding:10px}
@media (max-width:760px){
 .entry{grid-template-columns:minmax(0,1fr);padding:18px 16px}
 .margin{border-left:0;padding-left:0;border-top:1px solid var(--rule);padding-top:14px;flex-direction:row;flex-wrap:wrap;align-items:center;justify-content:space-between}
 .cols,.jhead{grid-template-columns:minmax(0,1fr)}
 .search{max-width:none;margin-left:0}
}
</style></head><body>
<div class="wrap">
<header class="top"><div><h1><a href="{{ url_for('queue', status='new') }}" style="text-decoration:none">JobPilot</a></h1>
 <p>SailPoint roles, verified, ranked against your resume.</p></div>
 <div class="figs">
  {% for name, n in week %}<div class="fig"><b>{{ n }}</b><span>{{ name }} applied this week</span></div>{% endfor %}
  <div class="fig"><b>{{ counts.approved }}</b><span>Approved, to apply</span></div>
  <div class="fig"><b>{{ counts.new }}</b><span>New to review</span></div>
 </div></header>
{% if not people %}<div class="flash">No profile yet. Create <code>{{ root }}/answers.yaml</code> (copy <code>config/answers.example.yaml</code>) to see match ratings, tailor and apply.</div>{% endif %}
{% with msgs = get_flashed_messages() %}{% for m in msgs %}<div class="flash">{{ m }}</div>{% endfor %}{% endwith %}
{{ body|safe }}
</div></body></html>"""

_QUEUE = r"""
<nav class="tabs">{% for t in tabs %}<a href="{{ url_for('queue', status=t, sort=sort) }}" class="{{ 'on' if t == status }}">{{ t|capitalize }}<i>{{ counts[t] }}</i></a>{% endfor %}</nav>
<div class="bar">
 <div class="seg" role="group" aria-label="Sort">{% for k, label in sorts.items() %}<a href="{{ url_for('queue', status=status, sort=k) }}" class="{{ 'on' if k == sort }}">{{ label }}</a>{% endfor %}</div>
 <label class="chk"><input type="checkbox" id="f-remote"> Remote only</label>
 <label class="chk"><input type="checkbox" id="f-salary"> Has salary</label>
 <label class="chk"><input type="checkbox" id="f-direct"> Direct employer only</label>
 <input class="search" id="f-q" type="search" placeholder="Search title or company" aria-label="Search">
</div>
{% if not items %}<div class="register"><div class="empty"><b>Nothing here yet</b>{% if status == 'new' %}New SailPoint roles arrive with each run: weekdays at 9am, 2pm and 9pm.{% else %}Jobs move here as you work through them.{% endif %}</div></div>{% else %}
<div class="register" id="reg">
{% for it in items %}{% set r = it.r %}
<article class="entry" data-remote="{{ 1 if it.remote == 'remote' else 0 }}" data-salary="{{ 1 if (r.salary or r.comp) else 0 }}" data-direct="{{ 1 if r.employer_type == 'direct' else 0 }}" data-q="{{ (r.title ~ ' ' ~ r.company)|lower }}">
 <div>
  <h2><a href="{{ url_for('job', key=r.dedup_key) }}">{{ r.title }}</a></h2>
  <p class="co">Company: <b>{{ r.company or 'not listed' }}</b></p>
  <dl class="facts">
   <div><dt>Location</dt><dd>{{ r.location or 'Not listed' }}</dd></div>
   <div><dt>{{ it.when_label }}</dt><dd>{{ it.when }}</dd></div>
   <div><dt>Salary</dt><dd>{{ r.salary or r.comp or 'Not listed' }}</dd></div>
   <div><dt>Found on</dt><dd>{{ r.publisher or r.source }}{% if r.ats and r.ats not in ('other', 'linkedin', 'indeed', 'ziprecruiter', 'adzuna') %} · applies via {{ r.ats|capitalize }}{% endif %}</dd></div>
  </dl>
  <div class="tags">{{ tags(r)|safe }}</div>
  {% if it.main and it.main.pct is not none %}<p class="skills">{% if it.main.have %}Your skills it asks for: <b>{{ it.main.have[:6]|join(', ') }}</b>{% if it.main.have|length > 6 %} and {{ it.main.have|length - 6 }} more{% endif %}.{% endif %}{% if it.main.missing %} Not on your resume: {{ it.main.missing[:4]|join(', ') }}.{% endif %}</p>{% endif %}
  {% if r.description %}<p class="snip">{{ r.description[:400] }}</p>{% endif %}
 </div>
 <div class="margin">
  {% if it.main %}<div class="verdict band-{{ it.main.band }}"><div class="pct">{{ it.main.pct ~ '%' if it.main.pct is not none else '—' }}</div>
   <div class="lbl">{{ it.main.label }}{% if people|length > 1 %} for {{ people[0].name }}{% endif %}</div>
   {% if it.main.pct is not none %}<div class="meter"><i style="width:{{ it.main.pct }}%"></i></div>{% endif %}</div>
  {% for p, m in it.others %}<div class="other">{{ p.name }}: <b>{{ m.pct ~ '%' if m.pct is not none else '—' }}</b> {{ m.label|lower }}</div>{% endfor %}{% endif %}
  <div class="other">Fit score {{ r.score }}</div>
  <div class="acts">{{ job_actions(r)|safe }}</div>
 </div>
 {% if it.lines %}<div class="people">{{ it.lines|safe }}</div>{% endif %}
</article>{% endfor %}
</div>{% endif %}
<script>{
 const ids=['f-remote','f-salary','f-direct'],q=document.getElementById('f-q');
 const load=()=>{try{return JSON.parse(localStorage.getItem('jp-filters')||'{}')}catch(e){return {}}};
 const save=s=>{try{localStorage.setItem('jp-filters',JSON.stringify(s))}catch(e){}};
 const st=load();ids.forEach(i=>{const el=document.getElementById(i);if(el)el.checked=!!st[i]});
 const apply=()=>{const s={};ids.forEach(i=>s[i]=document.getElementById(i).checked);save(s);
  const text=(q.value||'').trim().toLowerCase();
  document.querySelectorAll('.entry').forEach(e=>{
   e.hidden=(s['f-remote']&&e.dataset.remote!=='1')||(s['f-salary']&&e.dataset.salary!=='1')||
            (s['f-direct']&&e.dataset.direct!=='1')||(text&&!e.dataset.q.includes(text));});};
 ids.forEach(i=>document.getElementById(i).addEventListener('change',apply));
 q.addEventListener('input',apply);apply();
}</script>"""

_JOB = r"""
<div class="jhead"><div>
  <p style="margin:0"><a href="{{ url_for('queue', status=back_tab) }}">Back to {{ back_tab|capitalize }}</a></p>
  <h1 style="margin-top:10px">{{ r.title }}</h1>
  <p class="co">Company: <b>{{ r.company or 'not listed' }}</b></p>
  <div class="tags">{{ tags(r)|safe }}</div></div>
 {% if mains %}<div class="verdict band-{{ mains[0][1].band }}"><div class="pct">{{ mains[0][1].pct ~ '%' if mains[0][1].pct is not none else '—' }}</div>
  <div class="lbl">{{ mains[0][1].label }} for {{ mains[0][0].name }}</div></div>{% endif %}
</div>
<div class="cols"><div>
 <div class="panel"><h3>Apply</h3>
  <div class="acts" style="margin-bottom:10px">{% if (r.apply_url or '').startswith(('https://','http://')) %}<a href="{{ r.apply_url }}" target="_blank" rel="noopener noreferrer">Company's apply page</a>&nbsp;&nbsp;{% endif %}{% if (r.url or '').startswith(('https://','http://')) %}<a href="{{ r.url }}" target="_blank" rel="noopener noreferrer">Posting on {{ r.publisher or r.source }}</a>{% endif %}</div>
  <div class="acts">{{ job_actions(r)|safe }}</div>
  {% if lines %}<div class="people" style="margin-top:14px">{{ lines|safe }}</div>{% endif %}</div>
 <div class="panel"><h3>Job description</h3><div class="desc">{{ r.description or 'No description saved. Open the posting.' }}</div></div>
</div><div>
 <div class="panel"><h3>At a glance</h3><table class="facts">
  <tr><th>Company</th><td>{{ r.company or 'Not listed' }}</td></tr>
  <tr><th>Location</th><td>{{ r.location or 'Not listed' }}</td></tr>
  <tr><th>Remote</th><td>{{ remote_text(r) }}</td></tr>
  <tr><th>Salary</th><td>{{ r.salary or r.comp or 'Not listed' }}</td></tr>
  <tr><th>{{ when_label }}</th><td>{{ when }}</td></tr>
  <tr><th>Found on</th><td>{{ r.publisher or r.source }}</td></tr>
  <tr><th>Applies via</th><td>{{ (r.ats or 'unknown')|capitalize }}</td></tr>
  <tr><th>Employer check</th><td>{{ emp_text(r) }}</td></tr>
  <tr><th>Fit score</th><td>{{ r.score }} / 100{% if r.reason %} ({{ r.reason }}){% endif %}</td></tr>
 </table></div>
 {% for p, m in mains %}<div class="panel"><h3>{{ p.name }}: {{ m.label|lower }}{% if m.pct is not none %} ({{ m.pct }}%){% endif %}</h3>
  {% if m.have %}<div>On the resume</div><div class="chips">{% for s in m.have %}<span class="chip">{{ s }}</span>{% endfor %}</div>{% endif %}
  {% if m.missing %}<div style="margin-top:10px">Asked for, not on the resume</div><div class="chips">{% for s in m.missing %}<span class="chip miss">{{ s }}</span>{% endfor %}</div>{% endif %}
  {% for rp, review in reviews if rp == p.slug %}<pre class="review">{{ review }}</pre>{% endfor %}</div>{% endfor %}
 <div class="panel"><h3>Employer</h3><p style="margin:0 0 10px;color:var(--mut)">{{ r.employer_reason or 'Not verified yet.' }}</p>
  <form class="i" method="post" action="{{ url_for('company') }}"><input type="hidden" name="t" value="{{ token }}">
   <input type="hidden" name="company" value="{{ r.company }}"><input type="hidden" name="back" value="{{ r.dedup_key }}">
   <button name="verdict" value="direct">Direct employer</button>
   <button name="verdict" value="consultancy">Consultancy: hide this company</button></form></div>
 <div class="panel"><h3>Notes</h3><form method="post" action="{{ url_for('notes', key=r.dedup_key) }}">
  <input type="hidden" name="t" value="{{ token }}"><textarea name="notes" id="notes">{{ r.notes or '' }}</textarea>
  <div style="margin-top:8px"><button>Save notes</button></div></form></div>
</div></div>"""

_EMP = {"direct": ("Direct employer", "ok"), "consultancy": ("Consultancy", "bad")}
# HTTP codes that mean "the site blocks automated checks", not "dead link".
_BLOCKED = ("HTTP 401", "HTTP 403", "HTTP 405", "HTTP 429", "HTTP 999")
_REM = {"remote": ("Remote", "ok"), "hybrid": ("Hybrid", "warn"), "onsite": ("On-site", "bad")}


def _parse(iso: str) -> Optional[datetime]:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(str(iso).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _ago(iso) -> str:
    dt = iso if isinstance(iso, datetime) else _parse(iso)
    if dt is None:
        return str(iso or "")[:10]
    s = max(0, (datetime.now(timezone.utc) - dt).total_seconds())
    if s < 3600:
        return f"{max(1, int(s // 60))} min ago"
    if s < 86400:
        h = int(s // 3600)
        return f"{h} hour{'s' if h != 1 else ''} ago"
    d = int(s // 86400)
    return "yesterday" if d == 1 else f"{d} days ago"


def _when(r) -> tuple[str, str, datetime]:
    """("Posted", "2 days ago", dt) from the posting date, else when found."""
    dt = _parse(r["posted_at"])
    if dt is not None:
        return "Posted", _ago(dt), dt
    found = _parse(r["first_seen"]) or datetime(1970, 1, 1, tzinfo=timezone.utc)
    return "Found", _ago(found), found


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

    def _skills():
        """{slug: skills on that person's base resume} for match ratings."""
        out = {}
        for p in list_people():
            try:
                out[p.slug] = resume_skills(base_resume_path(p.dir))
            except Exception:
                out[p.slug] = None
        return out

    # These helpers return HTML; every value that can come from a job posting
    # goes through escape(), since postings are untrusted web content.
    def btn(key, label, endpoint, cls="", **fields):
        hidden = "".join(f'<input type="hidden" name="{escape(k)}" value="{escape(v)}">'
                         for k, v in fields.items())
        return (f'<form class="i" method="post" action="{escape(url_for(endpoint, key=key))}">'
                f'<input type="hidden" name="t" value="{token}">{hidden}'
                f'<button class="{escape(cls)}">{escape(label)}</button></form>')

    def remote_of(r):
        return r["remote_verified"] or ("remote" if r["workplace"] == "remote" else "")

    def tags(r):
        out = []
        label, cls = _REM.get(remote_of(r), ("Remote not confirmed", "warn"))
        out.append(f'<span class="tag {cls}">{label}</span>')
        label, cls = _EMP.get(r["employer_type"] or "", ("Employer not verified", ""))
        out.append(f'<span class="tag {cls}" title="{escape(r["employer_reason"] or "")}">{label}</span>')
        for f in (r["flags"] or "").split(","):
            f = f.strip()
            if f and f.removeprefix("link ") not in _BLOCKED and f not in (
                    "remote unconfirmed", "hybrid", "onsite"):
                out.append(f'<span class="tag warn">{escape(f)}</span>')
        if r["link_ok"] == 0 and (r["link_note"] or "") not in _BLOCKED:
            out.append(f'<span class="tag bad">Link: {escape(r["link_note"] or "not working")}</span>')
        return "".join(out)

    def remote_text(r):
        return {"remote": "Remote", "hybrid": "Hybrid (posting says)",
                "onsite": "On-site (posting says)"}.get(remote_of(r), "Not confirmed")

    def emp_text(r):
        return {"direct": "Direct employer", "consultancy": "Consultancy / staffing"}.get(
            r["employer_type"] or "", "Not verified")

    def resume_bits(key, p, a, detail):
        st = (a["tailor_state"] if a else "") or ""
        note = (a["tailor_note"] if a else "") or ""
        if st == "running":
            return '<span class="st">Tailoring resume…</span>'
        if st == "error":
            return (f'<span class="st bad" title="{escape(note)}">Tailoring failed</span>'
                    + (f' <span class="st">{escape(note)}</span>' if detail else ""))
        if a and a["resume_path"]:
            link = (f'<a href="{escape(url_for("resume", key=key, person=p.slug))}" '
                    f'target="_blank">tailored resume ↗</a>')
            warn = (f' <span class="st" style="color:var(--warn)" title="{escape(note)}">'
                    f'check wording</span>' if note.startswith("Check:") else "")
            return link + warn
        return '<span class="st">base resume</span>'

    def person_line(r, p, a, m, detail):
        key = r["dedup_key"]
        st = (a["status"] if a else "") or ""
        parts = [f'<span class="n">{escape(p.name)}</span>']
        if m is not None and m.pct is not None:
            parts.append(f'<span class="st">{m.pct}% match</span>')
        if st:
            when = f" {_ago(a['applied_at'])}" if st == "applied" and a["applied_at"] else ""
            cls = "bad" if st == "rejected" else "ok"
            parts.append(f'<span class="st {cls}">{escape(st.capitalize())}{when}</span>')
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

    def people_lines(r, apps, matches, detail=False):
        if (r["status"] or "new") != "approved" and not apps:
            return ""
        return "".join(person_line(r, p, apps.get(p.slug), matches.get(p.slug), detail)
                       for p in list_people())

    def job_actions(r):
        return " ".join(btn(r["dedup_key"], label, "status", cls=cls, status=new)
                        for label, new, cls in _JOB_NEXT.get(r["status"] or "new", []))

    def page(body_tpl, title="", refresh=None, **ctx):
        people = list_people()
        with _db(db_path) as db:
            counts = db.tab_counts(len(people))
            by = db.applied_since_by_person(
                (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds"))
        week = [(p.name, by.get(p.slug, 0)) for p in people] or [("You", 0)]
        helpers = dict(tags=tags, job_actions=job_actions, token=token, tabs=_TABS,
                       counts=counts, people=people, remote_text=remote_text,
                       emp_text=emp_text, sorts=_SORTS)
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
        sort = request.args.get("sort", "newest")
        if status not in STATUSES or sort not in _SORTS:
            abort(404)
        people = list_people()
        skills = _skills()
        with _db(db_path) as db:
            rows = db.jobs_for_tab(status, len(people))
            all_apps = {r["dedup_key"]: db.apps(r["dedup_key"]) for r in rows}
        items = []
        for r in rows:
            text = f"{r['title'] or ''}\n{r['description'] or ''}"
            matches = {p.slug: match(text, skills[p.slug]) for p in people
                       if skills.get(p.slug) is not None}
            label, when, dt = _when(r)
            main = matches.get(people[0].slug) if people else None
            best = max([m.pct or 0 for m in matches.values()] + [0])
            items.append(dict(
                r=r, when_label=label, when=when, dt=dt, remote=remote_of(r), best=best,
                main=main, others=[(p, matches[p.slug]) for p in people[1:] if p.slug in matches],
                lines=people_lines(r, all_apps[r["dedup_key"]], matches)))
        if sort == "newest":
            items.sort(key=lambda it: it["dt"], reverse=True)
        elif sort == "match":
            items.sort(key=lambda it: (it["best"], it["r"]["score"] or 0), reverse=True)
        else:  # rows already come Tier 1 first, then by score
            pass
        refresh = 5 if _running([r["dedup_key"] for r in rows]) else None
        return page(_QUEUE, title=status.capitalize(), refresh=refresh,
                    items=items, status=status, sort=sort)

    def _row(key):
        with _db(db_path) as db:
            r = db.get(key)
        if r is None:
            abort(404)
        return r

    @app.get("/job/<key>")
    def job(key):
        r = _row(key)
        people = list_people()
        skills = _skills()
        with _db(db_path) as db:
            apps = db.apps(key)
        text = f"{r['title'] or ''}\n{r['description'] or ''}"
        matches = {p.slug: match(text, skills[p.slug]) for p in people
                   if skills.get(p.slug) is not None}
        mains = [(p, matches[p.slug]) for p in people if p.slug in matches]
        reviews = []
        for p in people:
            a = apps.get(p.slug)
            rp = job_dir(key, p.dir) / "review.txt"
            if a and a["resume_path"] and rp.exists():
                reviews.append((p.slug, rp.read_text(encoding="utf-8")[:4000]))
        label, when, _ = _when(r)
        back_tab = r["status"] if r["status"] in ("new", "approved", "skipped") else "applied"
        return page(_JOB, title=r["title"], refresh=5 if _running([key]) else None,
                    r=r, mains=mains, reviews=reviews, back_tab=back_tab,
                    when_label=label, when=when,
                    lines=people_lines(r, apps, matches, detail=True))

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
        flash(f"Tailoring {p.name}'s resume with Claude (your Pro plan). This page "
              "refreshes when it's done, in about a minute.")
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
        flash(f"Browser opening as {p.name}. Click Fill on each form page, review it, "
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
