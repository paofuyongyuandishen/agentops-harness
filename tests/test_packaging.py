"""What an installed copy would get, checked without building one.

This machine has no network, so `pip wheel .` cannot run here. What can be checked is the
part that goes wrong silently: the manifest names a package that does not exist, the
database schema is left out of the wheel, the console script points at a function that was
renamed, or the distribution name collides with one already on PyPI.

A wheel built with those defects installs cleanly and fails on the first write.
"""
from __future__ import annotations

import importlib
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _manifest() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_the_distribution_name_is_not_one_pypi_already_has():
    # `agentops` is taken on PyPI by an unrelated project, so `pip install agentops` would
    # fetch somebody else's code. The import name has to move with the distribution name:
    # two different packages claiming one top-level module is a conflict `pip` cannot
    # resolve, and it reports it as a file-overwrite warning rather than an error.
    name = _manifest()["project"]["name"]
    assert name == "agentops-harness"
    assert (ROOT / "src" / "agentops_harness" / "__init__.py").exists()
    assert not (ROOT / "src" / "agentops").exists(), "the old import name must be gone"


def test_the_version_has_one_home():
    import agentops_harness

    assert _manifest()["project"]["version"] == agentops_harness.__version__


def test_the_schema_ships_with_the_package():
    # schema.sql is read at import time, not generated. A wheel without it installs
    # cleanly and then fails on the first write with "no such table: records" -- which
    # looks like a broken install of the database rather than a missing data file.
    manifest = _manifest()
    data = manifest["tool"]["setuptools"]["package-data"]["agentops_harness"]
    assert "db/*.sql" in data
    schema = ROOT / "src" / "agentops_harness" / "db" / "schema.sql"
    assert schema.exists() and "CREATE TABLE" in schema.read_text(encoding="utf-8")


def test_the_console_script_points_at_something_that_exists():
    target = _manifest()["project"]["scripts"]["agentops-harness"]
    module_name, func_name = target.split(":")
    func = getattr(importlib.import_module(module_name), func_name)
    assert callable(func)


def test_the_runtime_dependency_list_is_short_and_honest():
    # Everything but the web layer runs on the standard library plus pydantic. If this
    # list grows, the README claim that the harness needs no infrastructure stops being
    # true, and the whole "you can run it in CI" argument goes with it.
    manifest = _manifest()
    assert manifest["project"]["dependencies"] == ["pydantic>=2"]
    assert "fastapi" in " ".join(manifest["project"]["optional-dependencies"]["web"])

def test_the_licence_is_in_the_repository_and_the_manifest_points_at_it():
    # A package with no licence file installs fine and cannot legally be used. The manifest
    # field alone is not enough either: PyPI needs the file itself to show the text.
    manifest = _manifest()
    assert manifest["project"]["license"] == {"file": "LICENSE"}
    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert text.startswith("MIT License")
    assert "Permission is hereby granted" in text


def test_the_readme_installs_the_name_the_manifest_ships():
    # The install line is the one instruction every reader follows. Letting it name the old
    # package is worse than having no line at all: `pip install agentops` succeeds and
    # installs somebody else's project.
    name = _manifest()["project"]["name"]
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"pip install {name}" in readme
    assert "pip install agentops " not in readme


def test_a_contributor_can_find_out_how_to_add_a_domain():
    # The Domain registry is the extension point; if the only description of it is in the
    # source, nobody outside this repository will get far enough to use it.
    guide = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "register(" in guide
    assert "ports.World" in guide or "World" in guide
    assert "python -m pytest" in guide
