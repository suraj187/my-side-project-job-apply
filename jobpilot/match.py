"""Job match rating: how many of the skills a posting asks for are on a resume.

Rule-based and free. Both texts are scanned for a fixed vocabulary of IAM /
SailPoint skills (with common spellings), then:

    match % = skills in the posting that also appear in the resume
              / skills in the posting

So "8 of 10 (80%) — missing: Terraform, Python" means the posting mentions 10
known skills and the resume shows 8 of them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# canonical name -> regex (matched case-insensitively on word boundaries)
_SKILLS: dict[str, str] = {
    "SailPoint IdentityIQ": r"identityiq|identity iq|\biiq\b",
    "SailPoint ISC / IdentityNow": r"identity security cloud|identitynow|identity now|\bisc\b",
    "BeanShell": r"beanshell",
    "Java": r"\bjava\b(?!script)",
    "PowerShell": r"powershell",
    "Python": r"\bpython\b",
    "SQL": r"\bsql\b",
    "REST APIs": r"\brest(ful)?\s*apis?\b|\brestful\b",
    "Okta": r"\bokta\b",
    "CyberArk": r"cyberark",
    "Saviynt": r"saviynt",
    "Ping Identity": r"\bping\s?(identity|federate|one|directory)\b",
    "ForgeRock": r"forgerock",
    "Entra ID / Azure AD": r"\bentra\b|azure ad\b|azure active directory",
    "Active Directory": r"active directory",
    "LDAP": r"\bldap\b",
    "SAML": r"\bsaml\b",
    "OAuth": r"\boauth",
    "OIDC": r"\boidc\b|openid connect",
    "SCIM": r"\bscim\b",
    "RBAC": r"\brbac\b|role[- ]based access",
    "SoD": r"\bsod\b|segregation of duties|separation of duties",
    "Access certifications": r"access certification|certification campaign|access review|recertification",
    "Joiner/Mover/Leaver": r"\bjml\b|joiner|leaver|\bmover\b",
    "Provisioning": r"provisioning",
    "Connectors": r"\bconnectors?\b",
    "Transforms": r"\btransforms\b",
    "Workflows": r"\bworkflows?\b",
    "Virtual Appliance": r"virtual appliance",
    "Workday": r"\bworkday\b",
    "ServiceNow": r"servicenow",
    "SOX": r"\bsox\b|sarbanes",
    "HIPAA": r"\bhipaa\b",
    "GDPR": r"\bgdpr\b",
    "PAM": r"\bpam\b|privileged access",
    "MFA / SSO": r"\bmfa\b|multi-factor|\bsso\b|single sign-on",
    "Zero Trust": r"zero[- ]trust",
    "Terraform": r"terraform",
    "AWS": r"\baws\b|amazon web services",
    "Azure": r"\bazure\b(?! ad)(?! active)",
    "GCP": r"\bgcp\b|google cloud",
    "CI/CD": r"\bci/cd\b|jenkins|github actions|azure devops",
    "Git": r"\bgit\b|bitbucket|github",
}
_COMPILED = {name: re.compile(rx, re.I) for name, rx in _SKILLS.items()}


def skills_in(text: str) -> set[str]:
    t = text or ""
    return {name for name, rx in _COMPILED.items() if rx.search(t)}


@dataclass
class Match:
    pct: Optional[int]                     # None when the posting names no known skills
    have: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        if self.pct is None:
            return "No skills listed"
        if self.pct >= 80:
            return "Excellent match"
        if self.pct >= 60:
            return "Good match"
        if self.pct >= 40:
            return "Fair match"
        return "Low match"

    @property
    def band(self) -> str:                 # for colors: ok / mid / low / none
        if self.pct is None:
            return "none"
        return "ok" if self.pct >= 70 else ("mid" if self.pct >= 45 else "low")


def match(job_text: str, resume_skills: set[str]) -> Match:
    wanted = skills_in(job_text)
    if not wanted:
        return Match(None)
    have = sorted(wanted & resume_skills)
    missing = sorted(wanted - resume_skills)
    return Match(round(100 * len(have) / len(wanted)), have, missing)


def resume_skills(resume_path: Path) -> Optional[set[str]]:
    """Skills on a resume file, or None if there's no resume yet."""
    try:
        return skills_in(Path(resume_path).read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        return None
