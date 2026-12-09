"""People who apply from this Mac, each with their own answers and resume.

Layout (all inside the git-ignored profile/ folder):

  profile/answers.yaml, resume.md, resume.pdf   the first person ("main")
  profile/tailored/<job>/                       their tailored resumes
  profile/mamata/answers.yaml, resume.md, ...   another person
  profile/mamata/tailored/<job>/

Add someone with:  python -m jobpilot.cli add-person Mamata

Safety rule used by apply/tailor: a file is only ever used for the person whose
folder it's in (owns()), so one person's resume can't be uploaded for another.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
MAIN = "main"
_RESERVED = {MAIN, "tailored"}


@dataclass(frozen=True)
class Person:
    slug: str          # stable id used in URLs and the database ("main", "mamata")
    name: str          # display name ("Suraj")
    dir: Path

    @property
    def answers_path(self) -> Path:
        return self.dir / "answers.yaml"

    @property
    def browser_dir(self) -> Path:
        default = "~/.jobpilot/chrome" if browser_channel() == "chrome" else "~/.jobpilot/browser"
        base = Path(os.environ.get("JOBPILOT_BROWSER_DIR", default)).expanduser()
        return base if self.slug == MAIN else base.with_name(f"{base.name}-{self.slug}")


def browser_channel() -> Optional[str]:
    """Which browser Apply opens: Google Chrome when it's installed on this Mac
    (JOBPILOT_BROWSER_CHANNEL=chromium to use Playwright's Chromium instead)."""
    env = os.environ.get("JOBPILOT_BROWSER_CHANNEL", "").strip().lower()
    if env:
        return None if env == "chromium" else env
    if sys.platform == "darwin" and Path("/Applications/Google Chrome.app").exists():
        return "chrome"
    return None


def profile_root() -> Path:
    return Path(os.environ.get("JOBPILOT_PROFILE_DIR", _REPO_ROOT / "profile")).expanduser()


def _display_name(answers: Path, fallback: str) -> str:
    try:
        data = yaml.safe_load(answers.read_text(encoding="utf-8")) or {}
        first = str(data.get("first_name") or "").strip()
    except Exception:
        first = ""
    return first or fallback.title()


def list_people() -> list[Person]:
    """Everyone with an answers.yaml: the main profile first, then the others."""
    root = profile_root()
    people: list[Person] = []
    if (root / "answers.yaml").exists():
        people.append(Person(MAIN, _display_name(root / "answers.yaml", "Me"), root))
    if root.is_dir():
        for sub in sorted(root.iterdir()):
            if (sub.is_dir() and sub.name not in _RESERVED
                    and (sub / "answers.yaml").exists()):
                people.append(Person(sub.name, _display_name(sub / "answers.yaml", sub.name), sub))
    return people


def get_person(who: Optional[str] = None) -> Person:
    """Find a person by slug or display name (case-insensitive). None -> the
    first one. Raises ValueError if there's no match."""
    people = list_people()
    if not people:
        raise ValueError(f"No profile yet. Create {profile_root() / 'answers.yaml'} "
                         "(copy config/answers.example.yaml).")
    if not who:
        return people[0]
    w = who.strip().lower()
    for p in people:
        if w in (p.slug, p.name.lower()):
            return p
    names = ", ".join(p.name for p in people)
    raise ValueError(f"No profile called {who!r}. Profiles: {names}")


def owns(person: Person, path: Path) -> bool:
    """True if `path` is inside this person's folder (and, for the main
    profile, not inside another person's subfolder)."""
    try:
        p = Path(path).resolve()
        home = person.dir.resolve()
    except OSError:
        return False
    if home != p and home not in p.parents:
        return False
    if person.slug == MAIN:
        for other in list_people():
            if other.slug != MAIN:
                od = other.dir.resolve()
                if p == od or od in p.parents:
                    return False
    return True


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())[:30]


def add_person(name: str) -> Person:
    """Create profile/<first name>/answers.yaml from the template.
    "Mamata Shrestha" -> profile/mamata/, used as `--as mamata`."""
    slug = slugify((name or "").strip().split()[0] if (name or "").strip() else "")
    if not slug or slug in _RESERVED:
        raise ValueError(f"Can't use {name!r} as a profile name.")
    d = profile_root() / slug
    d.mkdir(parents=True, exist_ok=True)
    ans = d / "answers.yaml"
    if not ans.exists():
        template = (_REPO_ROOT / "config" / "answers.example.yaml").read_text(encoding="utf-8")
        first = name.strip().split()[0] if name.strip() else slug.title()
        template = re.sub(r"(?m)^first_name: .*$", f"first_name: {first}", template, count=1)
        ans.write_text(template, encoding="utf-8")
    return Person(slug, _display_name(ans, slug), d)
