"""Profiles: discovery, lookup, adding people, and the cross-person file guard."""

import pytest

from jobpilot import profiles as P


@pytest.fixture()
def two(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBPILOT_PROFILE_DIR", str(tmp_path))
    (tmp_path / "answers.yaml").write_text("first_name: Suraj\n")
    m = P.add_person("Mamata Shrestha")
    return tmp_path, m


def test_list_and_get(two):
    root, m = two
    people = P.list_people()
    assert [(p.slug, p.name) for p in people] == [("main", "Suraj"), ("mamata", "Mamata")]
    assert P.get_person().slug == "main"
    assert P.get_person("Mamata").slug == "mamata" and P.get_person("MAIN").name == "Suraj"
    with pytest.raises(ValueError, match="Profiles: Suraj, Mamata"):
        P.get_person("nobody")
    assert "first_name: Mamata" in m.answers_path.read_text()


def test_tailored_folder_is_not_a_person(two):
    root, m = two
    (root / "tailored" / "abc").mkdir(parents=True)
    assert [p.slug for p in P.list_people()] == ["main", "mamata"]
    with pytest.raises(ValueError):
        P.add_person("tailored")


def test_owns_blocks_cross_person_files(two):
    root, m = two
    main = P.get_person("main")
    assert P.owns(main, root / "resume.pdf")
    assert P.owns(main, root / "tailored" / "x" / "resume.pdf")
    assert not P.owns(main, root / "mamata" / "resume.pdf")      # hers, not his
    assert P.owns(m, root / "mamata" / "tailored" / "x" / "resume.pdf")
    assert not P.owns(m, root / "resume.pdf")                    # his, not hers
    assert not P.owns(m, root / "mamata" / ".." / "resume.pdf")  # no path tricks


def test_separate_browser_profiles(two):
    root, m = two
    assert P.get_person("main").browser_dir != m.browser_dir
    assert m.browser_dir.name.endswith("-mamata")
