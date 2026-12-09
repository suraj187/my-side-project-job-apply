"""Assisted apply: a real browser fills the application form; YOU click Submit.

Run from the dashboard ("Apply" button) or ``python -m jobpilot.cli apply <id>``.
A Chromium window opens on the posting with a small JobPilot toolbar:

  [Fill this page]  fills every empty field it has an answer for
  [I submitted it]  marks the job Applied in your dashboard, closes the window
  [Not applying]    closes the window, leaves the job as it was

Guarantees:
- It never clicks Submit/Next/Apply. The only clicks are on dropdown options it
  is filling in.
- It never overwrites a field you already filled, never ticks consent boxes,
  and answers EEO questions with "decline" unless you set otherwise.
- Answers come only from profile/answers.yaml. Anything it can't answer is
  outlined in red and listed in the toolbar for you to do by hand.
- It won't fill on LinkedIn/Indeed pages (their terms forbid automation); click
  through to the company's own site first.
- Workday: create the account / sign in yourself (use your password manager).
  The browser profile is kept in ~/.jobpilot/browser so you stay signed in.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import yaml

log = logging.getLogger("jobpilot.apply")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_NO_AUTOFILL_HOSTS = ("linkedin.com", "indeed.com", "glassdoor.com", "ziprecruiter.com")

_DECLINE = re.compile(r"decline|don.?t wish|do not wish|prefer not|not to (say|answer|"
                      r"disclose|self)|choose not|rather not", re.I)

# (profile key, label regex). Order matters: specific before generic.
_RULES: list[tuple[str, str]] = [
    ("preferred_name", r"preferred (first )?name|nick ?name"),
    ("first_name", r"\bfirst\s*name|given name|legal first"),
    ("last_name", r"\blast\s*name|family name|surname|legal last"),
    ("full_name", r"^(full |legal |your )?name$"),
    ("email", r"e-?mail"),
    ("phone", r"phone|mobile|cell"),
    ("linkedin", r"linkedin"),
    ("github", r"github"),
    ("website", r"website|portfolio|personal (site|url)|^url$"),
    ("address", r"address line 1|street address|^address$"),
    ("zip", r"zip|postal"),
    # "Location (City)" on Greenhouse wants "City, ST", so location goes first.
    ("location", r"location|where are you (currently )?(based|located)|city,? state"),
    ("city", r"^city$|\bcity\b"),
    ("state", r"^state\b|\bstate( or province)?$|province"),
    ("country", r"^country\b|country of residence"),
    ("current_company", r"current (company|employer)|most recent (company|employer)"),
    ("current_title", r"current (job )?title|current (role|position)"),
    ("years_experience", r"years of (relevant |professional |total )?experience|how many years"),
    ("needs_sponsorship", r"sponsor|visa"),
    ("work_authorized_us", r"authori[sz]ed to work|legally (authorized|eligible|permitted)|"
                           r"eligib\w* to work|right to work|work authori"),
    ("salary_expectation", r"salary|compensation|pay (expectation|requirement)|desired pay"),
    ("start_date", r"start date|notice period|when can you start|available to start|availability"),
    ("willing_to_relocate", r"relocat"),
    ("how_did_you_hear", r"how did you (hear|find|learn)|referral source|^source$"),
    ("eeo.hispanic", r"hispanic|latin[oax]"),
    ("eeo.gender", r"gender|\bsex\b"),
    ("eeo.race", r"\brace\b|ethnic"),
    ("eeo.veteran", r"veteran"),
    ("eeo.disability", r"disabilit"),
]
_SKIP_LABEL = re.compile(r"phone (type|extension)|country code|extension|captcha|password|"
                         r"cover letter|signature", re.I)


# ----- profile ----------------------------------------------------------------

def answers_path() -> Path:
    """The main person's answers file (others: profiles.Person.answers_path)."""
    from .profiles import profile_root
    return profile_root() / "answers.yaml"


def load_answers(path: Optional[Path] = None) -> dict[str, Any]:
    path = path or answers_path()
    if not path.exists():
        raise FileNotFoundError(
            f"Missing {path}. Copy config/answers.example.yaml there and fill it in.")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must be a YAML mapping")
    return data


def _get(profile: dict, key: str) -> str:
    if key == "full_name":
        return " ".join(x for x in (str(profile.get("first_name") or ""),
                                    str(profile.get("last_name") or "")) if x).strip()
    if key == "location":
        city, state = profile.get("city"), profile.get("state")
        return ", ".join(str(x) for x in (city, state) if x)
    cur: Any = profile
    for part in key.split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    if key.startswith("eeo.") and not cur:
        return "Decline to self-identify"
    return "" if cur is None else str(cur).strip()


def norm_label(label: str) -> str:
    t = re.sub(r"\s+", " ", (label or "").replace("*", " ")).strip().lower()
    return re.sub(r"\(?\s*(required|optional)\s*\)?$", "", t).strip(" :?")


def answer_for(label: str, profile: dict) -> tuple[Optional[str], str]:
    """Return (answer, rule) for a question label, or (None, "") if unknown."""
    lab = norm_label(label)
    if not lab or _SKIP_LABEL.search(lab):
        return None, ""
    for item in profile.get("custom") or []:
        try:
            if item and re.search(str(item.get("match", "")), lab, re.I):
                return str(item.get("answer", "")), f"custom:{item.get('match')}"
        except re.error:
            continue
    for key, pattern in _RULES:
        if re.search(pattern, lab, re.I):
            val = _get(profile, key)
            return (val or None), key
    return None, ""


def pick_option(options: list[str], answer: str) -> Optional[int]:
    """Index of the option that best matches the answer, or None."""
    if not options or answer is None:
        return None
    a = answer.strip().lower()
    clean = [re.sub(r"\s+", " ", o or "").strip().lower() for o in options]
    if _DECLINE.search(a):
        for i, o in enumerate(clean):
            if _DECLINE.search(o):
                return i
    for i, o in enumerate(clean):
        if o == a:
            return i
    if a in ("yes", "no"):
        for i, o in enumerate(clean):
            if re.match(rf"{a}\b", o):
                return i
        return None
    for i, o in enumerate(clean):
        if o.startswith(a) or (len(a) >= 3 and a in o):
            return i
    return None


def resume_for(app_row, profile: dict, person) -> Optional[Path]:
    """This person's tailored PDF for the job if there is one, else their base
    resume.pdf. Only files inside this person's own folder are ever returned,
    so one person's resume can't be uploaded for another."""
    from .profiles import owns

    cands: list[Path] = []
    if app_row is not None and app_row["resume_path"]:
        cands.append(Path(app_row["resume_path"]))
    base = profile.get("resume_pdf")
    if base:
        p = Path(str(base)).expanduser()
        cands += [p] if p.is_absolute() else [person.dir / p, _REPO_ROOT / p]
    cands.append(person.dir / "resume.pdf")
    for c in cands:
        if (c.suffix.lower() in (".pdf", ".docx", ".doc") and c.exists()
                and owns(person, c)):
            return c
    return None


# ----- in-page code -----------------------------------------------------------

# Collect fillable fields in one frame; tags each with data-jp="<n>".
_SCAN_JS = r"""
() => {
  const txt = el => (el && (el.innerText || el.textContent) || '').replace(/\s+/g,' ').trim();
  const byId = id => id ? document.getElementById(id) : null;
  const labelOf = el => {
    const lb = el.getAttribute('aria-labelledby');
    if (lb) { const t = lb.split(/\s+/).map(i => txt(byId(i))).join(' ').trim(); if (t) return t; }
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l && txt(l)) return txt(l); }
    const anc = el.closest('label'); if (anc && txt(anc)) return txt(anc);
    if (el.getAttribute('aria-label')) return el.getAttribute('aria-label');
    const grp = el.closest('fieldset, [role=radiogroup], [role=group]');
    if (grp) { const lg = grp.querySelector('legend') || byId(grp.getAttribute('aria-labelledby'));
               if (lg && txt(lg)) return txt(lg); }
    let box = el.parentElement;
    for (let i = 0; i < 4 && box; i++, box = box.parentElement) {
      const l = box.querySelector('label, legend, .label, [class*="label"], [class*="question"]');
      if (l && txt(l) && !l.contains(el)) return txt(l);
    }
    return el.getAttribute('placeholder') || el.getAttribute('name') || '';
  };
  const visible = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const required = (el, label) => el.required || el.getAttribute('aria-required') === 'true'
    || /\*\s*$|\*\s|required/i.test(label || '');
  window.__jpN = window.__jpN || 0;
  const tag = el => { if (!el.dataset.jp) el.dataset.jp = String(++window.__jpN); return el.dataset.jp; };
  const out = [], radios = {};
  for (const el of document.querySelectorAll('input, textarea, select, [role=combobox]')) {
    if (el.disabled) continue;
    const isCombo = el.getAttribute('role') === 'combobox' || !!el.getAttribute('aria-autocomplete');
    if (el.readOnly && !isCombo) continue;
    const type = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['hidden','submit','button','reset','image','search','password'].includes(type)) continue;
    if (type === 'file') {
      out.push({id: tag(el), kind: 'file', label: labelOf(el), filled: el.files && el.files.length > 0,
                required: required(el, labelOf(el)), accept: el.accept || ''});
      continue;
    }
    if (!visible(el)) continue;
    if (type === 'radio') {
      const g = el.name || ('_' + tag(el));
      const grp = el.closest('fieldset, [role=radiogroup]') || el.parentElement.parentElement;
      (radios[g] = radios[g] || {kind: 'radio', label: '', options: [], ids: [], filled: false, required: false, grp});
      radios[g].options.push(txt(el.closest('label')) || labelOf(el));
      radios[g].ids.push(tag(el));
      radios[g].filled = radios[g].filled || el.checked;
      radios[g].required = radios[g].required || el.required;
      continue;
    }
    if (type === 'checkbox') continue;               // consent boxes are yours to tick
    const label = labelOf(el);
    if (el.tagName === 'SELECT') {
      const opts = [...el.options].map(o => o.text.trim());
      const placeholder = el.selectedIndex <= 0 || /^(select|choose|--|please)/i.test(opts[el.selectedIndex] || '');
      out.push({id: tag(el), kind: 'select', label, options: opts, filled: !placeholder,
                required: required(el, label)});
    } else if (isCombo) {
      // A chosen value shows as a "single value" chip next to the input
      // (react-select, Greenhouse, Ashby). Treat any such chip as filled.
      const box = el.closest('[class*="control"], [class*="container"], [class*="select"]') || el.parentElement;
      const chip = box && box.querySelector('[class*="singleValue"], [class*="single-value"], [class*="multiValue"], [class*="selected-value"], [data-value]');
      out.push({id: tag(el), kind: 'combobox', label, filled: !!(el.value || (chip && txt(chip))),
                required: required(el, label)});
    } else {
      out.push({id: tag(el), kind: el.tagName === 'TEXTAREA' ? 'textarea' : 'text', label,
                filled: !!el.value, required: required(el, label)});
    }
  }
  for (const g of Object.values(radios)) {
    const lg = g.grp && (g.grp.querySelector('legend') || byId(g.grp.getAttribute('aria-labelledby')));
    let label = lg ? txt(lg) : '';
    if (!label && g.grp) { const q = g.grp.querySelector('label, [class*="label"], [class*="question"]');
                           label = q && !q.querySelector('input') ? txt(q) : txt(g.grp).split(g.options[0])[0]; }
    out.push({id: g.ids[0], ids: g.ids, kind: 'radio', label: label || '', options: g.options,
              filled: g.filled, required: g.required || /\*/.test(label)});
  }
  return out;
}
"""

_MARK_JS = r"""
(ids) => {
  for (const el of document.querySelectorAll('[data-jp-todo]')) { el.style.outline = ''; el.removeAttribute('data-jp-todo'); }
  for (const id of ids) { const el = document.querySelector(`[data-jp="${id}"]`);
    if (el) { el.style.outline = '3px solid #cf222e'; el.setAttribute('data-jp-todo', '1'); } }
}
"""

_TOOLBAR_JS = r"""
(() => {
  if (window.top !== window || window.__jpToolbar) return;
  window.__jpToolbar = true;
  const mount = () => {
    if (!document.body || document.getElementById('jobpilot-toolbar')) return;
    const host = document.createElement('div');
    host.id = 'jobpilot-toolbar';
    host.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483647;';
    const root = host.attachShadow({mode: 'open'});
    root.innerHTML = `
      <style>
        .box{font:13px -apple-system,Segoe UI,Arial,sans-serif;background:#fff;color:#1f2328;
             border:1px solid #d0d7de;border-radius:10px;box-shadow:0 6px 24px rgba(0,0,0,.18);
             padding:10px 12px;max-width:340px}
        .t{font-weight:700;margin-bottom:6px} .row{display:flex;gap:6px;flex-wrap:wrap}
        button{font-family:inherit;font-weight:600;font-size:12px;border-radius:6px;border:1px solid #d0d7de;padding:6px 10px;cursor:pointer;background:#f6f8fa}
        #fill{background:#1f883d;color:#fff;border-color:#1f883d}
        #msg{margin-top:8px;color:#57606a;white-space:pre-wrap;max-height:160px;overflow:auto}
      </style>
      <div class="box"><div class="t" id="who">JobPilot — you click Submit</div>
        <div class="row"><button id="fill">Fill this page</button>
          <button id="done">I submitted it</button><button id="skip">Not applying</button></div>
        <div id="msg">Review the posting, open the application form, then click Fill.</div></div>`;
    if (window.__jpWho) root.getElementById('who').textContent =
      'Applying as ' + window.__jpWho + ' — you click Submit';
    const send = a => window.jobpilotAction && window.jobpilotAction(a);
    root.getElementById('fill').onclick = () => { root.getElementById('msg').textContent = 'Filling…'; send('fill'); };
    root.getElementById('done').onclick = () => send('submitted');
    root.getElementById('skip').onclick = () => send('skip');
    window.__jpStatus = m => { root.getElementById('msg').textContent = m; };
    document.documentElement.appendChild(host);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount); else mount();
  setInterval(mount, 1500);   // SPAs (Workday) sometimes wipe the page
})();
"""


# ----- filling ----------------------------------------------------------------

@dataclass
class FillReport:
    filled: list[str] = field(default_factory=list)
    todo: list[str] = field(default_factory=list)      # required, couldn't answer
    skipped: int = 0                                     # already had a value

    def summary(self) -> str:
        head = f"Filled {len(self.filled)} field(s)."
        if self.skipped:
            head += f" Left {self.skipped} that already had a value."
        if self.todo:
            tail = "Needs you (outlined red):\n- " + "\n- ".join(self.todo[:12])
        else:
            tail = "Nothing required left that I can see. Review it, then Submit yourself."
        return f"{head}\n{tail}"


def _fill_combobox(frame, sel: str, answer: str) -> bool:
    box = frame.locator(sel)
    box.click()
    box.fill(answer)
    opts = frame.locator("[role=option]")
    try:
        opts.first.wait_for(timeout=2500)
    except Exception:
        box.press("Escape")
        return False
    texts = opts.all_inner_texts()
    idx = pick_option(texts, answer)
    if idx is None:
        box.press("Escape")
        return False
    opts.nth(idx).click()
    return True


def fill_frame(frame, profile: dict, resume: Optional[Path], report: FillReport) -> None:
    fields = frame.evaluate(_SCAN_JS)
    todo_ids: list[str] = []
    for f in fields:
        label = f.get("label") or ""
        short = norm_label(label)[:70] or "(unlabeled field)"
        if f.get("filled"):
            report.skipped += 1
            continue
        sel = f'[data-jp="{f["id"]}"]'
        kind = f["kind"]
        try:
            if kind == "file":
                if resume and re.search(r"resume|cv|curriculum", label, re.I) and \
                        not re.search(r"cover", label, re.I):
                    frame.locator(sel).set_input_files(str(resume))
                    report.filled.append(f"resume: {resume.name}")
                elif f.get("required"):
                    report.todo.append(short)
                    todo_ids.append(f["id"])
                continue
            answer, rule = answer_for(label, profile)
            ok = False
            if answer:
                if kind in ("text", "textarea"):
                    frame.locator(sel).fill(answer)
                    ok = True
                elif kind == "select":
                    i = pick_option(f.get("options") or [], answer)
                    if i is not None:
                        frame.locator(sel).select_option(index=i)
                        ok = True
                elif kind == "radio":
                    i = pick_option(f.get("options") or [], answer)
                    if i is not None:
                        frame.locator(f'[data-jp="{f["ids"][i]}"]').check()
                        ok = True
                elif kind == "combobox":
                    ok = _fill_combobox(frame, sel, answer)
            if ok:
                report.filled.append(f"{short} ← {rule}")
            elif f.get("required"):
                report.todo.append(short)
                todo_ids.append(f["id"])
        except Exception as exc:
            log.debug("fill failed for %s (%s)", short, exc)
            if f.get("required"):
                report.todo.append(short)
                todo_ids.append(f["id"])
    frame.evaluate(_MARK_JS, todo_ids)


def fill_page(page, profile: dict, resume: Optional[Path]) -> FillReport:
    report = FillReport()
    host = (urlsplit(page.url).netloc or "").lower()
    if any(h in host for h in _NO_AUTOFILL_HOSTS):
        report.todo.append("This is a job board page. Click through to the company's "
                           "own application site, then click Fill there.")
        return report
    for frame in page.frames:            # Greenhouse forms are often in an iframe
        try:
            fill_frame(frame, profile, resume, report)
        except Exception as exc:
            log.debug("frame skipped (%s)", exc)
    return report


# ----- the session ------------------------------------------------------------

class AssistSession:
    """Owns the browser for one job. Drive it with start() / step() / close()."""

    def __init__(self, url: str, profile: dict, resume: Optional[Path], *,
                 user_data_dir: Optional[Path] = None, headless: bool = False,
                 executable_path: Optional[str] = None, ats: str = "", who: str = ""):
        self.url, self.profile, self.resume, self.ats = url, profile, resume, ats
        self.who = who
        self.user_data_dir = user_data_dir or Path(
            os.environ.get("JOBPILOT_BROWSER_DIR", "~/.jobpilot/browser")).expanduser()
        self.headless = headless
        self.executable_path = executable_path or os.environ.get("JOBPILOT_CHROMIUM")
        self.actions: list[tuple[str, Any]] = []
        self.outcome: Optional[str] = None      # "submitted" | "skip" | "closed"
        self._pw = self._ctx = None

    def start(self) -> None:
        from playwright.sync_api import sync_playwright
        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        kw: dict[str, Any] = {"headless": self.headless, "viewport": None}
        if self.executable_path:
            kw["executable_path"] = self.executable_path
        from .profiles import browser_channel
        channel = browser_channel()              # "chrome" when installed
        if channel and not self.executable_path:
            kw["channel"] = channel
        self._ctx = self._pw.chromium.launch_persistent_context(str(self.user_data_dir), **kw)
        self._ctx.expose_binding(
            "jobpilotAction", lambda source, action: self.actions.append((action, source)))
        if self.who:
            self._ctx.add_init_script(f"window.__jpWho = {json.dumps(self.who)};")
        self._ctx.add_init_script(_TOOLBAR_JS)
        page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        page.goto(self.url, wait_until="domcontentloaded")
        if self.ats == "workday":
            self._status(page, "Workday: click Apply, then sign in or create your "
                               "account yourself. On each form page, click Fill.")

    def _status(self, page, msg: str) -> None:
        try:
            page.evaluate("m => window.__jpStatus && window.__jpStatus(m)", msg)
        except Exception:
            pass

    def step(self, wait_ms: int = 300) -> bool:
        """Handle queued toolbar clicks. Returns False once the session is over."""
        if self.outcome:
            return False
        pages = [p for p in self._ctx.pages if not p.is_closed()]
        if not pages:
            self.outcome = "closed"
            return False
        try:
            pages[0].wait_for_timeout(wait_ms)       # lets Playwright deliver events
        except Exception:
            self.outcome = "closed"
            return False
        while self.actions:
            action, source = self.actions.pop(0)
            page = source.get("page") if isinstance(source, dict) else None
            page = page or pages[0]
            if action == "fill":
                report = fill_page(page, self.profile, self.resume)
                self._status(page, report.summary())
                log.info("fill: %d filled, %d todo", len(report.filled), len(report.todo))
            elif action in ("submitted", "skip"):
                self.outcome = action
                return False
        return True

    def close(self) -> None:
        for obj in (self._ctx, self._pw):
            try:
                if obj is self._pw and obj:
                    obj.stop()
                elif obj:
                    obj.close()
            except Exception:
                pass


def assisted_apply(db_path: str, dedup_key: str, person=None) -> str:
    """Open the job in a browser as one person and wait. Returns the outcome."""
    from .db import DB
    from .profiles import Person, get_person

    who = person if isinstance(person, Person) else get_person(person)
    profile = load_answers(who.answers_path)
    db = DB(db_path)
    try:
        row = db.get(dedup_key)
        if row is None:
            raise ValueError("job not found")
        resume = resume_for(db.app(dedup_key, who.slug), profile, who)
        # Prefer the company's own apply page over the job-board listing.
        url, ats = (row["apply_url"] or row["url"]), row["ats"] or ""
    finally:
        db.close()

    sess = AssistSession(url, profile, resume, ats=ats, who=who.name,
                         user_data_dir=who.browser_dir)
    try:
        sess.start()
        while sess.step():
            pass
    finally:
        sess.close()

    if sess.outcome == "submitted":
        db = DB(db_path)
        try:
            db.set_app_status(dedup_key, who.slug, "applied")
            row = db.get(dedup_key)
            used = resume.name if resume else "no resume uploaded"
            note = (row["notes"] + "\n" if row and row["notes"] else "") + \
                f"{who.name} applied with assisted apply ({used})."
            db.update_fields(dedup_key, notes=note)
        finally:
            db.close()
    return sess.outcome or "closed"
