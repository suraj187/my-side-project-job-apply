"""SailPoint gate, 2-tier ordering, flags, and verification-aware rescoring."""

from jobpilot.config import Criteria
from jobpilot.filters import passes_hard_filters
from jobpilot.models import Job
from jobpilot.rank import rank, rescore

CRIT = Criteria(titles=["SailPoint IAM Engineer", "IAM Engineer", "IAM Developer"],
                keywords=["sailpoint", "iam", "identity governance", "beanshell"],
                consulting_firm_keywords=["apex systems"], min_score=30)


def _jobs():
    return [
        Job(source="jsearch", title="IAM Engineer", company="Acme Corp",
            url="https://linkedin.com/jobs/1", location="Remote - US", remote=True,
            workplace="remote", publisher="LinkedIn",
            description="SailPoint IdentityIQ IIQ beanshell identity governance. Fully remote."),
        Job(source="jsearch", title="SailPoint IIQ Developer", company="Apex Systems",
            url="https://indeed.com/jobs/2", location="Dallas, TX", publisher="Indeed",
            description="Our client seeks a SailPoint IIQ developer. C2C. identity governance."),
        Job(source="adzuna", title="Identity Engineer", company="BigBank",
            url="https://adzuna.com/jobs/3", location="Remote, USA", remote=True,
            workplace="remote", publisher="Adzuna",
            description="SailPoint Identity Security Cloud ISC. Remote within US. iam."),
        Job(source="jsearch", title="IAM Engineer", company="CloudCo",
            url="https://linkedin.com/jobs/4", location="Remote - US", publisher="LinkedIn",
            description="Okta and Ping identity. SSO MFA. Generic access management role."),
        Job(source="jsearch", title="SailPoint Developer", company="Onsite Inc",
            url="https://linkedin.com/jobs/5", location="Atlanta, GA", publisher="LinkedIn",
            description="SailPoint IdentityIQ role. iam identity governance."),
    ]


def test_gate_tiers_and_flags():
    kept, dropped = [], {}
    for j in _jobs():
        ok, why = passes_hard_filters(j, CRIT)
        (kept.append(j) if ok else dropped.__setitem__(j.company, why))
    assert dropped["CloudCo"] == "not SailPoint"
    assert dropped["Apex Systems"].startswith("staffing/consulting")
    ranked = rank(kept, CRIT)
    assert [j.company for j in ranked] == ["Acme Corp", "Onsite Inc", "BigBank"]
    assert [j.tier for j in ranked] == [1, 1, 2]          # LinkedIn leads regardless of score
    assert ranked[2].score > ranked[1].score              # ...even when Tier 2 scores higher
    assert "remote unconfirmed" in ranked[1].flags


def test_rescore_uses_verified_remote():
    j = _jobs()[4]
    passes_hard_filters(j, CRIT)
    ranked = rank([j], CRIT)
    before = ranked[0].score
    j.remote_verified, j.workplace, j.remote = "remote", "remote", True
    rescore([j], CRIT)
    assert "remote unconfirmed" not in j.flags and j.score > before
    j.remote_verified, j.workplace, j.remote = "onsite", "onsite", None
    j.link_ok, j.link_note = False, "posting expired"
    rescore([j], CRIT)
    assert "onsite" in j.flags and "link posting expired" in j.flags
