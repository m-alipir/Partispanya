"""Packaging, metadata, and third-party attribution verification tests (P0.6 / R12, E08)."""

from __future__ import annotations

import tomllib
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_readme_and_wheel_force_include() -> None:
    pyproject_path = REPO_ROOT / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    readme = data["project"]["readme"]
    assert readme == "README.md"
    assert (REPO_ROOT / readme).is_file()

    force_include = (
        data["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    )
    assert "adapters" in force_include
    assert "skills" in force_include
    assert (REPO_ROOT / "adapters").is_dir()
    assert (REPO_ROOT / "skills").is_dir()


def test_third_party_notices_attributions() -> None:
    notices_path = REPO_ROOT / "THIRD_PARTY_NOTICES.md"
    assert notices_path.is_file()
    content = notices_path.read_text(encoding="utf-8")

    for required in (
        "rtk-ai/rtk",
        "Apache License 2.0",
        "src/agent_hub/exec_filter.py",
        "Graphify-Labs/graphify",
        "MIT",
        "NOTICE",
        "ccusage",
        "CCManager",
        "CCPM",
    ):
        assert required in content, f"Missing required attribution term: {required!r}"


def test_hatchling_wheel_contains_adapters_and_skills(tmp_path: Path) -> None:
    hatchling_wheel = pytest.importorskip("hatchling.builders.wheel")
    builder = hatchling_wheel.WheelBuilder(root=str(REPO_ROOT))
    wheel_path = Path(builder.build(directory=str(tmp_path)))
    assert wheel_path.is_file()

    with zipfile.ZipFile(wheel_path, "r") as zf:
        names = set(zf.namelist())

    assert any(
        n.endswith("agent_hub/adapters/antigravity/token_guard.py") for n in names
    ), "Wheel missing adapters/antigravity/token_guard.py"
    assert any(
        n.endswith("agent_hub/adapters/codex/codex-pre-cmd.mjs") for n in names
    ), "Wheel missing adapters/codex/codex-pre-cmd.mjs"
    assert any(
        n.endswith("agent_hub/skills/multi-agent-orchestration/SKILL.md") for n in names
    ), "Wheel missing skills/multi-agent-orchestration/SKILL.md"
