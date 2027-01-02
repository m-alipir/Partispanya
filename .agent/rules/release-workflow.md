---
trigger: always_on
description: Auto-commit, push, and GitHub release workflow for Partispanya after verified features or fixes.
---

# Partispanya Release Workflow (Auto-Ship)

In the Partispanya repository, whenever a feature (`feat`) or bug fix (`fix`) is completed and full verification tests pass (`pytest` + `node --check`), do **not** wait for the user to remind you to commit, push, or cut a release:

1. **Sync Version (6 files):** Bump patch/minor version consistently in:
   - `pyproject.toml` (`version`)
   - `src/agent_hub/__init__.py` (`__version__`)
   - `adapters/codex/codex-session-start.mjs` (`PARTISPANYA_VERSION`)
   - `tests/test_multiprofile_and_unity_pack.py` (`agent_hub.__version__` assertion)
   - `README.md` (`Version-X.Y.Z` badge)
   - `README.tr.md` (`Version-X.Y.Z` badge)
2. **Verify Green Suite:** Run `node --check` on touched `.mjs` files and full `pytest -q` (delegate heavy test runs / git commit+push to a Worker if `orchestrator-lock` is active).
3. **Commit, Push & Release:**
   - Stage only intentional repo files (never secrets, `.venv`, or temporary dumps).
   - Commit with conventional commit message including `(vX.Y.Z)`.
   - Push `main`, create annotated tag `vX.Y.Z`, push the tag, and publish a GitHub Release via `gh release create vX.Y.Z --title "vX.Y.Z" --notes "..."`.
4. **Exceptions (Do NOT auto-release):**
   - Read-only Q&A / diagnostic turns.
   - Explicit user instruction ("commit/push yapma", "release atma", "sadece lokal dene").
   - Work-in-progress / failing tests / unverified changes.
