from __future__ import annotations

import base64
import importlib.util
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import resource_tracker
from pathlib import Path

import pytest

from quimera.runtime.config import ToolRuntimeConfig
from quimera.runtime.models import ToolCall, ToolResult
from quimera.runtime.policy import ToolPolicyError
from quimera.runtime.tools.browser.service import BrowserService, BrowserWorkerTimeout
from quimera.runtime.tools.browser.tools import BrowserTool, BrowserToolValidator
from quimera.session_paths import SessionPaths
from quimera.workspace import Workspace


def _config(tmp_path: Path) -> ToolRuntimeConfig:
    workspace = Workspace(tmp_path)
    return ToolRuntimeConfig(
        workspace=workspace,
        session_paths=SessionPaths(workspace),
    )


def test_browser_validator_accepts_local_file_inside_workspace(tmp_path: Path):
    page = tmp_path / "index.html"
    page.write_text("<h1>ok</h1>", encoding="utf-8")
    validator = BrowserToolValidator(_config(tmp_path))

    validator.validate(ToolCall("start_browser", {"url": page.as_uri()}))


def test_browser_validator_rejects_local_file_outside_workspace(tmp_path: Path):
    validator = BrowserToolValidator(_config(tmp_path))

    with pytest.raises(ToolPolicyError, match="fora da workspace"):
        validator.validate(ToolCall("start_browser", {"url": Path("/tmp/outside.html").as_uri()}))


def test_browser_validator_requires_click_target(tmp_path: Path):
    validator = BrowserToolValidator(_config(tmp_path))

    with pytest.raises(ToolPolicyError, match="selector.*x.*y"):
        validator.validate(ToolCall("click_element", {"session_id": "abc"}))


def test_capture_page_screenshot_path_is_confined_to_workspace(tmp_path: Path):
    validator = BrowserToolValidator(_config(tmp_path))

    with pytest.raises(ToolPolicyError, match="Screenshot fora do diretório de artefatos"):
        validator.validate(
            ToolCall(
                "capture_page_screenshot",
                {"session_id": "abc", "path": "../../outside.png"},
            )
        )


class _FakePage:
    url = "about:blank"

    def set_default_timeout(self, timeout):
        pass

    def on(self, event, handler):
        pass

    def title(self):
        return ""

    def evaluate(self, expression, arg=None):
        return {"width": 1272, "height": 635}


class _FakeChromium:
    def __init__(self):
        self.launch_options = {}
        self.context_options = {}

    def launch(self, **options):
        self.launch_options = options
        return self

    def new_context(self, **options):
        self.context_options = options
        return self

    def new_page(self):
        return _FakePage()


@pytest.mark.parametrize(
    ("args", "launch_flags", "context_options"),
    [
        (
            {"headless": True, "width": 1440, "height": 900},
            [],
            {"viewport": {"width": 1440, "height": 900}, "device_scale_factor": 1.0},
        ),
        (
            {"headless": False, "width": 1440, "height": 900},
            ["--window-size=1440,900"],
            {"no_viewport": True},
        ),
        (
            {"headless": False, "device_scale_factor": 2},
            ["--window-size=1280,720", "--force-device-scale-factor=2.0"],
            {"no_viewport": True},
        ),
    ],
)
def test_start_browser_visible_window_does_not_freeze_viewport(args, launch_flags, context_options):
    """Com janela visível, a página acompanha o redimensionamento da janela."""
    chromium = _FakeChromium()
    playwright = type("FakePlaywright", (), {"chromium": chromium})()
    service = BrowserService(_worker_process=True)

    started = service._start_session(playwright, {}, {"executable_path": "chrome", **args})

    assert chromium.launch_options["args"] == ["--disable-dev-shm-usage", *launch_flags]
    assert chromium.context_options == {"ignore_https_errors": True, **context_options}
    assert started["viewport"] == {"width": 1272, "height": 635}


def test_capture_page_screenshot_custom_path_stays_inside_session(tmp_path: Path, monkeypatch):
    tool = BrowserTool(_config(tmp_path))

    def execute_screenshot(call, operation, timeout_seconds=30):
        output_path = Path(call.arguments["path"])
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"\x89PNG\r\n\x1a\nimage")
        return ToolResult(ok=True, tool_name=call.name)

    monkeypatch.setattr(tool, "_execute", execute_screenshot)
    result = tool.capture_page_screenshot(
        ToolCall(
            "capture_page_screenshot",
            {"session_id": "session-123", "path": "reports/home.png"},
        )
    )

    expected = (
        tool.config.session_paths.artifacts_dir
        / "browser"
        / "session-123"
        / "reports"
        / "home.png"
    ).resolve()
    assert result.data["path"] == str(expected)
    assert expected.is_file()
    tool.shutdown()


def test_capture_page_screenshot_includes_native_mcp_image(tmp_path: Path, monkeypatch):
    tool = BrowserTool(_config(tmp_path))
    image_bytes = b"\x89PNG\r\n\x1a\nimage"

    def execute_screenshot(call, operation, timeout_seconds=30):
        output_path = Path(call.arguments["path"])
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(image_bytes)
        return ToolResult(ok=True, tool_name=call.name, data={"bytes": len(image_bytes)})

    monkeypatch.setattr(tool, "_execute", execute_screenshot)
    result = tool.capture_page_screenshot(
        ToolCall("capture_page_screenshot", {"session_id": "abc", "path": "shot.png"})
    )

    assert result.ok is True
    assert result.data["mimeType"] == "image/png"
    assert result.data["image_inline"] is True
    assert result.content_blocks[0]["type"] == "image"
    assert result.content_blocks[0]["mimeType"] == "image/png"
    assert base64.b64decode(result.content_blocks[0]["data"]) == image_bytes
    assert Path(result.data["path"]).parent.name == "abc"
    tool.shutdown()


def test_capture_page_screenshot_omits_oversized_inline_image(tmp_path: Path, monkeypatch):
    tool = BrowserTool(_config(tmp_path))
    monkeypatch.setattr(tool, "max_inline_screenshot_bytes", 3)

    def execute_screenshot(call, operation, timeout_seconds=30):
        output_path = Path(call.arguments["path"])
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"large")
        return ToolResult(ok=True, tool_name=call.name)

    monkeypatch.setattr(tool, "_execute", execute_screenshot)
    result = tool.capture_page_screenshot(
        ToolCall("capture_page_screenshot", {"session_id": "abc", "path": "shot.jpg"})
    )

    assert result.ok is True
    assert result.content_blocks == []
    assert result.data["mimeType"] == "image/jpeg"
    assert result.data["image_inline"] is False
    assert "excede o limite" in result.content
    tool.shutdown()


@pytest.mark.skipif(
    importlib.util.find_spec("playwright") is None
    or not any(shutil.which(name) for name in ("google-chrome", "chromium", "chromium-browser")),
    reason="Playwright ou Chrome/Chromium indisponível",
)
def test_browser_service_timeout_terminates_stuck_worker_and_recovers(tmp_path: Path):
    service = BrowserService(Workspace(tmp_path))
    try:
        first = service.execute(
            "start",
            {"url": "about:blank", "headless": True},
            timeout_seconds=20,
        )
        first_session_id = first["session_id"]
        first_process = service._process
        assert first_process is not None
        first_pid = first_process.pid

        started_at = time.monotonic()
        with pytest.raises(BrowserWorkerTimeout, match="sessões do browser foram encerradas"):
            service.execute(
                "evaluate",
                {
                    "session_id": first_session_id,
                    "expression": "() => new Promise(() => {})",
                },
                timeout_seconds=1,
            )
        elapsed = time.monotonic() - started_at

        assert elapsed < 5
        assert service._process is None

        second = service.execute(
            "start",
            {"url": "about:blank", "headless": True},
            timeout_seconds=20,
        )
        second_process = service._process
        assert second_process is not None
        assert second_process.pid != first_pid
        assert second["session_id"] != first_session_id

        status = service.execute("status", timeout_seconds=10)
        assert [item["session_id"] for item in status["sessions"]] == [
            second["session_id"]
        ]
    finally:
        service.shutdown()


@pytest.mark.skipif(
    importlib.util.find_spec("playwright") is None
    or not any(shutil.which(name) for name in ("google-chrome", "chromium", "chromium-browser")),
    reason="Playwright ou Chrome/Chromium indisponível",
)
def test_browser_service_does_not_depend_on_multiprocessing_resource_tracker(tmp_path: Path):
    """A stale inherited tracker FD must not prevent browser worker startup."""
    tracker = resource_tracker._resource_tracker
    previous_fd = tracker._fd
    previous_pid = tracker._pid
    read_fd, stale_fd = os.pipe()
    os.close(read_fd)
    os.close(stale_fd)
    tracker._fd = stale_fd
    tracker._pid = None

    service = BrowserService(Workspace(tmp_path))
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            started = pool.submit(
                service.execute,
                "start",
                {"url": "about:blank", "headless": True},
                timeout_seconds=20,
            ).result(timeout=25)
        assert started["session_id"]
    finally:
        service.shutdown()
        tracker._fd = previous_fd
        tracker._pid = previous_pid


@pytest.mark.skipif(
    importlib.util.find_spec("playwright") is None
    or not any(shutil.which(name) for name in ("google-chrome", "chromium", "chromium-browser")),
    reason="Playwright ou Chrome/Chromium indisponível",
)
def test_browser_tool_end_to_end_with_dom_console_and_screenshot(tmp_path: Path):
    page = tmp_path / "game.html"
    page.write_text(
        """
        <!doctype html>
        <html>
          <head><title>Browser Test</title></head>
          <body>
            <input
              id="name"
              oninput="const next = this.cloneNode(true); next.value = this.value; this.replaceWith(next)"
            />
            <button id="go" onclick="window.clicked = true; console.log('clicked')">Go</button>
            <canvas id="game" width="320" height="180"></canvas>
            <script>window.clicked = false; console.log('ready')</script>
          </body>
        </html>
        """,
        encoding="utf-8",
    )
    tool = BrowserTool(_config(tmp_path))
    session_id = None
    try:
        started = tool.start_browser(
            ToolCall(
                "start_browser",
                {"url": page.as_uri(), "width": 800, "height": 600},
            )
        )
        assert started.ok, started.error
        session_id = started.data["session_id"]
        assert started.data["title"] == "Browser Test"

        snapshot = tool.get_page_snapshot(
            ToolCall("get_page_snapshot", {"session_id": session_id})
        )
        assert snapshot.ok, snapshot.error
        assert any(item["selector"] == "#go" for item in snapshot.data["elements"])
        assert any(item["tag"] == "canvas" for item in snapshot.data["elements"])

        typed = tool.type_text(
            ToolCall(
                "type_text",
                {
                    "session_id": session_id,
                    "selector": "#name",
                    "text": "Quimera",
                    "delay_ms": 1,
                },
            )
        )
        assert typed.ok, typed.error
        assert typed.data["value"] == "Quimera"

        clicked = tool.click_element(
            ToolCall("click_element", {"session_id": session_id, "selector": "#go"})
        )
        assert clicked.ok, clicked.error

        evaluated = tool.evaluate_javascript(
            ToolCall(
                "evaluate_javascript",
                {
                    "session_id": session_id,
                    "expression": "() => ({clicked: window.clicked, value: document.querySelector('#name').value})",
                },
            )
        )
        assert evaluated.ok, evaluated.error
        assert evaluated.data["value"] == {"clicked": True, "value": "Quimera"}

        console = tool.read_console_logs(
            ToolCall("read_console_logs", {"session_id": session_id, "limit": 20})
        )
        assert console.ok, console.error
        texts = [event.get("text") for event in console.data["events"]]
        assert "ready" in texts
        assert "clicked" in texts

        screenshot = tool.capture_page_screenshot(
            ToolCall(
                "capture_page_screenshot",
                {"session_id": session_id, "path": "test.png"},
            )
        )
        assert screenshot.ok, screenshot.error
        output = tmp_path / screenshot.data["path"]
        assert output.is_file()
        assert output.stat().st_size > 0
        assert output.parent.name == session_id
    finally:
        if session_id:
            tool.close_browser(ToolCall("close_browser", {"session_id": session_id}))
        tool.shutdown()
        tool.shutdown()
