"""SQLite storage. Tracks every job by dedup_key so runs only surface what's new.

Also holds the apply-workflow state the dashboard edits (status, tailored
resume, applied date) and a per-company verdict cache (direct employer vs
consultancy) that the user can override.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from .models import Job

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    dedup_key      TEXT PRIMARY KEY,
    source         TEXT,
    title          TEXT,
    company        TEXT,
    url            TEXT,
    location       TEXT,
    workplace      TEXT,
    comp           TEXT,
    posted_at      TEXT,
    external_id    TEXT,
    publisher      TEXT,
    score          INTEGER,
    reason         TEXT,
    flags          TEXT,
    status         TEXT DEFAULT 'new',
    first_seen     TEXT,
    last_seen      TEXT,
    notion_row_id  TEXT
);
CREATE TABLE IF NOT EXISTS applications (
    dedup_key          TEXT,
    person             TEXT,      -- profiles.Person.slug ("main", "mamata")
    status             TEXT DEFAULT '',   -- "" | applied | interview | offer | rejected
    status_changed_at  TEXT,
    applied_at         TEXT,
    resume_path        TEXT,
    tailor_state       TEXT DEFAULT '',   -- "" | running | done | error
    tailor_note        TEXT,
    PRIMARY KEY (dedup_key, person)
);
CREATE TABLE IF NOT EXISTS companies (
    slug        TEXT PRIMARY KEY,
    name        TEXT,
    verdict     TEXT,      -- "direct" | "consultancy" | "unknown"
    reason      TEXT,
    source      TEXT,      -- "auto" | "user" (user overrides always win)
    updated_at  TEXT
);
"""

# Columns added after the first release. _migrate() adds any that an existing
# database is missing, so upgrading never requires a manual ALTER or a rebuild.
_LATER_COLUMNS = {
    "publisher": "TEXT",
    "notion_row_id": "TEXT",
    "tier": "INTEGER",
    "description": "TEXT",
    "apply_url": "TEXT",
    # verification (verify.py)
    "ats": "TEXT",
    "remote_verified": "TEXT",
    "salary": "TEXT",
    "employer_type": "TEXT",
    "employer_reason": "TEXT",
    "link_ok": "INTEGER",
    "link_note": "TEXT",
    # apply workflow (dashboard / tailor / apply)
    "status_changed_at": "TEXT",
    "applied_at": "TEXT",
    "resume_path": "TEXT",
    "tailor_state": "TEXT",     # "" | "running" | "done" | "error"
    "tailor_note": "TEXT",
    "notes": "TEXT",
}

STATUSES = ("new", "approved", "applied", "interview", "offer", "rejected", "skipped")
# Job-level triage (shared): new -> approved | skipped.
# Per-person progress lives in the applications table:
APP_STATUSES = ("", "applied", "interview", "offer", "rejected")
_APP_EDITABLE = {"resume_path", "tailor_state", "tailor_note"}

# Fields the dashboard/tailor/apply code may change via update_fields().
_EDITABLE = {
    "status", "resume_path", "tailor_state", "tailor_note", "notes",
    "description", "ats", "remote_verified", "salary", "employer_type",
    "employer_reason", "link_ok", "link_note", "applied_at", "score", "flags",
}

# Verification fields copied from a Job onto its row.
_VERIFY_FIELDS = ("ats", "remote_verified", "salary", "employer_type",
                  "employer_reason", "link_ok", "link_note")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def company_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


class DB:
    def __init__(self, path: str):
        # check_same_thread=False: the dashboard opens one DB per request, but
        # background tailoring threads also write; each uses its own DB object.
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Add any columns missing from an older database (idempotent)."""
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(jobs)")}
        for col, coltype in _LATER_COLUMNS.items():
            if col not in have:
                self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {coltype}")

    # ----- pipeline -----------------------------------------------------------

    def is_known(self, dedup_key: str) -> bool:
        cur = self.conn.execute("SELECT 1 FROM jobs WHERE dedup_key = ?", (dedup_key,))
        return cur.fetchone() is not None

    def upsert(self, job: Job) -> bool:
        """Insert a new job (returns True) or refresh last_seen (returns False)."""
        row = job.to_row()
        now = _now()
        if self.is_known(row["dedup_key"]):
            self.conn.execute(
                "UPDATE jobs SET last_seen=?, score=?, reason=?, flags=?, tier=? "
                "WHERE dedup_key=?",
                (now, row["score"], row["reason"], row["flags"], row.get("tier"),
                 row["dedup_key"]),
            )
            self.conn.commit()
            return False
        self.conn.execute(
            """INSERT INTO jobs
               (dedup_key, source, title, company, url, location, workplace, comp,
                posted_at, external_id, publisher, score, reason, flags, status,
                first_seen, last_seen, status_changed_at, tier, description,
                ats, remote_verified, salary, employer_type, employer_reason,
                link_ok, link_note, apply_url)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (row["dedup_key"], row["source"], row["title"], row["company"], row["url"],
             row["location"], row["workplace"], row["comp"], row["posted_at"],
             row["external_id"], row.get("publisher", ""), row["score"], row["reason"],
             row["flags"], "new", now, now, now, row.get("tier"),
             row.get("description", ""),
             *(row.get(f) for f in _VERIFY_FIELDS), row.get("apply_url", "")),
        )
        self.conn.commit()
        return True

    def recent(self, status: Optional[str] = None, limit: int = 100) -> list[sqlite3.Row]:
        q = "SELECT * FROM jobs"
        params: list = []
        if status:
            q += " WHERE status = ?"
            params.append(status)
        q += " ORDER BY score DESC, first_seen DESC LIMIT ?"
        params.append(limit)
        return list(self.conn.execute(q, params))

    # ----- dashboard ----------------------------------------------------------

    def get(self, dedup_key: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM jobs WHERE dedup_key = ?", (dedup_key,)).fetchone()

    def find(self, key_prefix: str) -> Optional[sqlite3.Row]:
        """Look a job up by a dedup_key prefix (as shown in the dashboard/CLI).
        Returns None unless exactly one job matches."""
        if not key_prefix or not re.fullmatch(r"[0-9a-f]{4,40}", key_prefix):
            return None
        rows = self.conn.execute(
            "SELECT * FROM jobs WHERE dedup_key LIKE ? LIMIT 2",
            (key_prefix + "%",)).fetchall()
        return rows[0] if len(rows) == 1 else None

    def list_jobs(self, status: Optional[str] = None, limit: int = 300) -> list[sqlite3.Row]:
        """Jobs for the dashboard: Tier 1 first, then score, newest first."""
        q = "SELECT * FROM jobs"
        params: list = []
        if status:
            q += " WHERE status = ?"
            params.append(status)
        q += (" ORDER BY COALESCE(tier, 2) ASC, score DESC, first_seen DESC"
              " LIMIT ?")
        params.append(limit)
        return list(self.conn.execute(q, params))

    def counts(self) -> dict[str, int]:
        out = {s: 0 for s in STATUSES}
        for r in self.conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"):
            out[r["status"] or "new"] = r["n"]
        return out

    def applied_since(self, iso_cutoff: str) -> int:
        r = self.conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE applied_at >= ?", (iso_cutoff,)).fetchone()
        return int(r[0] or 0)

    def set_status(self, dedup_key: str, status: str) -> None:
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        now = _now()
        if status == "applied":
            self.conn.execute(
                "UPDATE jobs SET status=?, status_changed_at=?, "
                "applied_at=COALESCE(applied_at, ?) WHERE dedup_key=?",
                (status, now, now, dedup_key))
        else:
            self.conn.execute(
                "UPDATE jobs SET status=?, status_changed_at=? WHERE dedup_key=?",
                (status, now, dedup_key))
        self.conn.commit()

    def update_fields(self, dedup_key: str, **fields: Any) -> None:
        bad = set(fields) - _EDITABLE
        if bad:
            raise ValueError(f"not editable: {sorted(bad)}")
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE jobs SET {cols} WHERE dedup_key=?",
                          (*fields.values(), dedup_key))
        self.conn.commit()

    # ----- per-person applications -------------------------------------------

    def app(self, dedup_key: str, person: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM applications WHERE dedup_key=? AND person=?",
            (dedup_key, person)).fetchone()

    def apps(self, dedup_key: str) -> dict[str, sqlite3.Row]:
        rows = self.conn.execute(
            "SELECT * FROM applications WHERE dedup_key=?", (dedup_key,)).fetchall()
        return {r["person"]: r for r in rows}

    def _ensure_app(self, dedup_key: str, person: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO applications (dedup_key, person) VALUES (?, ?)",
            (dedup_key, person))

    def update_app(self, dedup_key: str, person: str, **fields: Any) -> None:
        bad = set(fields) - _APP_EDITABLE
        if bad:
            raise ValueError(f"not editable: {sorted(bad)}")
        self._ensure_app(dedup_key, person)
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)
            self.conn.execute(
                f"UPDATE applications SET {cols} WHERE dedup_key=? AND person=?",
                (*fields.values(), dedup_key, person))
        self.conn.commit()

    def set_app_status(self, dedup_key: str, person: str, status: str) -> None:
        if status not in APP_STATUSES:
            raise ValueError(f"unknown application status {status!r}")
        now = _now()
        self._ensure_app(dedup_key, person)
        self.conn.execute(
            "UPDATE applications SET status=?, status_changed_at=?, applied_at="
            "CASE WHEN ?='applied' THEN COALESCE(applied_at, ?) ELSE applied_at END "
            "WHERE dedup_key=? AND person=?",
            (status, now, status, now, dedup_key, person))
        self.conn.commit()

    def reset_running_tailors(self) -> None:
        msg = "interrupted — click Tailor again"
        self.conn.execute("UPDATE applications SET tailor_state='error', tailor_note=? "
                          "WHERE tailor_state='running'", (msg,))
        self.conn.execute("UPDATE jobs SET tailor_state='error', tailor_note=? "
                          "WHERE tailor_state='running'", (msg,))
        self.conn.commit()

    def jobs_for_tab(self, tab: str, n_people: int, limit: int = 300) -> list[sqlite3.Row]:
        """Rows for a dashboard tab.

        new / skipped -> the job's shared triage status.
        approved      -> approved and someone still hasn't applied.
        applied / interview / offer / rejected -> anyone's application is there.
        """
        order = " ORDER BY COALESCE(j.tier, 2) ASC, j.score DESC, j.first_seen DESC LIMIT ?"
        if tab in ("new", "skipped"):
            q, params = "SELECT j.* FROM jobs j WHERE j.status = ?", [tab]
        elif tab == "approved":
            q = ("SELECT j.* FROM jobs j WHERE j.status = 'approved' AND "
                 "(SELECT COUNT(*) FROM applications a WHERE a.dedup_key = j.dedup_key "
                 " AND a.status != '') < ?")
            params = [max(1, n_people)]
        elif tab in ("applied", "interview", "offer", "rejected"):
            q = ("SELECT j.* FROM jobs j WHERE j.status = ? OR EXISTS (SELECT 1 FROM "
                 "applications a WHERE a.dedup_key = j.dedup_key AND a.status = ?)")
            params = [tab, tab]
        else:
            raise ValueError(f"unknown tab {tab!r}")
        return list(self.conn.execute(q + order, (*params, limit)))

    def tab_counts(self, n_people: int) -> dict[str, int]:
        return {t: len(self.jobs_for_tab(t, n_people, limit=100000)) for t in STATUSES}

    def applied_since_by_person(self, iso_cutoff: str) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT person, COUNT(*) AS n FROM applications WHERE applied_at >= ? "
            "GROUP BY person", (iso_cutoff,)).fetchall()
        return {r["person"]: r["n"] for r in rows}

    # ----- company verdicts ---------------------------------------------------

    def company_verdict(self, name: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM companies WHERE slug = ?", (company_slug(name),)).fetchone()

    def set_company_verdict(self, name: str, verdict: str, reason: str,
                            source: str = "auto") -> None:
        """Record a verdict. An automatic verdict never replaces a user one."""
        slug = company_slug(name)
        if not slug:
            return
        existing = self.company_verdict(name)
        if existing is not None and existing["source"] == "user" and source != "user":
            return
        self.conn.execute(
            "INSERT INTO companies (slug, name, verdict, reason, source, updated_at) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(slug) DO UPDATE SET "
            "name=excluded.name, verdict=excluded.verdict, reason=excluded.reason, "
            "source=excluded.source, updated_at=excluded.updated_at",
            (slug, name, verdict, reason, source, _now()))
        if source == "user":
            # Keep existing jobs from this company consistent with the override.
            self.conn.execute(
                "UPDATE jobs SET employer_type=?, employer_reason=? "
                "WHERE lower(company) = lower(?)", (verdict, reason, name))
            if verdict == "consultancy":
                self.conn.execute(
                    "UPDATE jobs SET status='skipped', status_changed_at=? "
                    "WHERE lower(company) = lower(?) AND status IN ('new','approved')",
                    (_now(), name))
        self.conn.commit()

    # ----- notion -------------------------------------------------------------

    def set_notion_row_id(self, dedup_key: str, notion_row_id: str) -> None:
        self.conn.execute("UPDATE jobs SET notion_row_id=? WHERE dedup_key=?",
                         (notion_row_id, dedup_key))
        self.conn.commit()

    def get_notion_id_map(self) -> dict[str, str]:
        """Return {dedup_key: notion_row_id} for all jobs with notion_row_id set."""
        rows = self.conn.execute("SELECT dedup_key, notion_row_id FROM jobs WHERE notion_row_id IS NOT NULL")
        return {row[0]: row[1] for row in rows}

    def close(self) -> None:
        self.conn.close()
