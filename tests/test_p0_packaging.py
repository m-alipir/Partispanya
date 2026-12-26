"""Packaging, metadata, and third-party attribution verification tests (P0.6 / R12, E08)."""

from __future__ import annotations

import tomllib
import os
import subprocess
import sys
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
    wheel_path = Path(next(iter(builder.build(directory=str(tmp_path)))))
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


def test_installed_wheel_discovers_bundled_skill_and_runs_codex_preview(
    tmp_path: Path,
) -> None:
    pytest.importorskip("hatchling.builders.wheel")
    import hatchling.builders.wheel

    wheel_path = Path(
        next(
            iter(
                hatchling.builders.wheel.WheelBuilder(root=str(REPO_ROOT)).build(
                    directory=str(tmp_path)
                )
            )
        )
    )
    install_dir = tmp_path / "installed"
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-deps", "--target", str(install_dir), str(wheel_path)],
        check=True,
        capture_output=True,
        text=True,
    )

    env = os.environ.copy()
    env["PYTHONPATH"] = str(install_dir)
    env["HOME"] = str(tmp_path / "isolated-home")
    env["USERPROFILE"] = env["HOME"]
    run_cwd = tmp_path / "outside-repository"
    run_cwd.mkdir()
    skill_check = subprocess.run(
        [
            sys.executable,
            "-c",
            "from agent_hub.skill_loader import get_bundled_skill_path; "
            "p=get_bundled_skill_path(); print(p); assert p.is_file()",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        cwd=run_cwd,
    )
    assert str(install_dir / "agent_hub" / "skills") in skill_check.stdout

    hub_command = install_dir / "bin" / ("hub.exe" if os.name == "nt" else "hub")
    assert hub_command.is_file()
    preview = subprocess.run(
        [str(hub_command), "sync", "--preview", "--agents", "codex", "--json"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        cwd=run_cwd,
    )
    assert '"agents": [\n    "codex"' in preview.stdout
    assert '"has_changes"' in preview.stdout
