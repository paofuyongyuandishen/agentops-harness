"""A package installed from a wheel has no repository around it to lean on.

Every path in this project used to be computed as "two directories up from the package",
which is the repository in a checkout and `Lib/` in site-packages. The failure was not a
missing default; it was a path that looked plausible and pointed at nothing --
`C:/tmp/_venvtest/Lib/fixtures/desk_base.json`.

These tests pin down what the package can know on its own: the task file it was given, the
directory that file lives in, and an explicit home when someone sets one.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness import config
from agentops_harness.tasks import fixture_bases, fixture_path, load_tasks


def test_the_root_is_the_repository_in_a_checkout():
    """Running from the checkout must not change behaviour for anyone."""
    assert (config.PROJECT_ROOT / "fixtures" / "desk_base.json").exists()
    assert (config.PROJECT_ROOT / "pyproject.toml").exists()


def test_a_package_with_no_repository_falls_back_to_where_you_are(tmp_path, monkeypatch):
    """An installed copy cannot guess a data directory, so it uses the working one.

    Anything else is a guess that produces a path-shaped error message far from the cause.
    """
    package = tmp_path / "site-packages" / "agentops_harness"
    package.mkdir(parents=True)
    monkeypatch.setattr(config, "__file__", str(package / "config.py"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTOPS_HOME", raising=False)

    assert config._project_root() == tmp_path.resolve()


def test_an_explicit_home_wins_over_both(tmp_path, monkeypatch):
    """A deployment has to be able to say where its worlds are."""
    home = tmp_path / "deploy"
    (home / "fixtures").mkdir(parents=True)
    monkeypatch.setenv("AGENTOPS_HOME", str(home))

    assert config._project_root() == home.resolve()


def test_a_task_file_brings_its_own_world_with_it(tmp_path):
    """A task set copied next to its fixture runs without being told where home is.

    The task file says `fixtures/desk_base.json`, which was always a claim about the
    repository that shipped it rather than about the machine reading it.
    """
    bundle = tmp_path / "bundle"
    (bundle / "fixtures").mkdir(parents=True)
    shutil.copy(ROOT / "fixtures" / "desk_base.json", bundle / "fixtures" / "desk_base.json")
    data = json.loads((ROOT / "fixtures" / "tasks_kickoff.json").read_text(encoding="utf-8"))
    rows = data["tasks"] if isinstance(data, dict) else data
    (bundle / "tasks.json").write_text(json.dumps({"tasks": rows[:1]}, ensure_ascii=False),
                                       encoding="utf-8")

    task = load_tasks(bundle / "tasks.json")[0]
    found = fixture_path(task, bundle)

    assert found == bundle / "fixtures" / "desk_base.json"
    assert found.exists()


def test_the_search_order_is_beside_the_task_file_then_home(tmp_path):
    """Both places are missing: name the one that was tried first, not a bare exception."""
    task = load_tasks(ROOT / "fixtures" / "tasks_kickoff.json")[0]
    empty = tmp_path / "nothing-here"
    empty.mkdir()

    elsewhere = fixture_path(task, empty, tmp_path / "also-nothing")

    assert not elsewhere.exists()
    assert elsewhere.parent == empty / "fixtures"


def test_a_task_file_one_directory_down_still_finds_its_world(tmp_path):
    """A bundle that keeps its task file inside fixtures/ must work too.

    The installed copy failed here first: it looked only beside the task file, so
    `fixtures/tasks_kickoff.json` produced `fixtures/fixtures/desk_base.json`.
    """
    bundle = tmp_path / "bundle"
    (bundle / "fixtures").mkdir(parents=True)
    shutil.copy(ROOT / "fixtures" / "desk_base.json", bundle / "fixtures" / "desk_base.json")
    data = json.loads((ROOT / "fixtures" / "tasks_kickoff.json").read_text(encoding="utf-8"))
    rows = data["tasks"] if isinstance(data, dict) else data
    (bundle / "fixtures" / "tasks.json").write_text(
        json.dumps({"tasks": rows[:1]}, ensure_ascii=False), encoding="utf-8")

    task = load_tasks(bundle / "fixtures" / "tasks.json")[0]
    found = fixture_path(task, *fixture_bases(bundle / "fixtures" / "tasks.json"))

    assert found == bundle / "fixtures" / "desk_base.json"


def test_a_task_file_that_is_not_there_says_so_and_exits_non_zero(tmp_path):
    """A typo in --tasks used to surface as a fixture FileNotFoundError three layers down."""
    from agentops_harness import run_eval

    missing = tmp_path / "nope.json"
    rc = run_eval.main(["--tasks", str(missing), "--out", str(tmp_path / "out")])

    assert rc == 2
    assert not (tmp_path / "out" / "results.csv").exists()

