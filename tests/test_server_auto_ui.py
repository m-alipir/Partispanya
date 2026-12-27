"""Unit tests for MCP startup dashboard UI auto-launch and `hub ui --no-open`."""

from __future__ import annotations

import subprocess
import sys
from unittest.mock import MagicMock

import pytest

from agent_hub import cli, server


def test_auto_ui_skipped_when_env_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_HUB_NO_AUTO_UI", "1")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    mock_popen = MagicMock()
    monkeypatch.setattr(server.subprocess, "Popen", mock_popen)

    assert server._ensure_ui_server_running() is False
    mock_popen.assert_not_called()


def test_auto_ui_skipped_during_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_HUB_NO_AUTO_UI", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_server_auto_ui.py::test_auto_ui_skipped_during_pytest")
    mock_popen = MagicMock()
    monkeypatch.setattr(server.subprocess, "Popen", mock_popen)

    assert server._ensure_ui_server_running() is False
    mock_popen.assert_not_called()


def test_auto_ui_skipped_when_port_already_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_HUB_NO_AUTO_UI", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(server, "_is_port_open", lambda _h, _p, timeout=0.2: True)
    mock_popen = MagicMock()
    monkeypatch.setattr(server.subprocess, "Popen", mock_popen)

    assert server._ensure_ui_server_running() is False
    mock_popen.assert_not_called()


def test_auto_ui_spawns_detached_when_port_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_HUB_NO_AUTO_UI", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(server, "_is_port_open", lambda _h, _p, timeout=0.2: False)
    mock_popen = MagicMock()
    monkeypatch.setattr(server.subprocess, "Popen", mock_popen)

    assert server._ensure_ui_server_running("127.0.0.1", 8765) is True
    mock_popen.assert_called_once()
    args, kwargs = mock_popen.call_args
    assert args[0] == [
        sys.executable,
        "-m",
        "agent_hub.cli",
        "ui",
        "--host",
        "127.0.0.1",
        "--port",
        "8765",
        "--no-open",
    ]
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs["close_fds"] is True


def test_cli_ui_no_open_flag_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    parser = cli.build_parser()
    ns = parser.parse_args(["ui", "--no-open", "--open"])
    assert ns.no_open is True
    assert ns.open is True

    captured: dict[str, object] = {}

    def _fake_start(host: str, port: int, open_browser: bool) -> None:
        captured["host"] = host
        captured["port"] = port
        captured["open_browser"] = open_browser

    import agent_hub.ui_server as ui_server

    monkeypatch.setattr(ui_server, "start_ui_server", _fake_start)
    assert cli._cmd_ui(ns) == 0
    assert captured["open_browser"] is False
