"""Standalone desktop launcher (native window via pywebview) for the US Tight-Coil Screener.

Double-clicking ``TightCoilScreener.exe`` launches the Streamlit server in-process
and opens the dashboard inside its own native Windows Edge WebView2 application
window (no external browser tab required). Passing CLI flags (e.g. ``--cli --once``
or ``--backtest``) runs the terminal screener directly.
"""

from __future__ import annotations

import asyncio
import ctypes
import os
import shutil
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, List, Optional


def _bundle_root() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent


def _app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _ensure_stdio(app_dir: Path, attach_console: bool = False) -> None:
    """Prevent crashes under PyInstaller --windowed where sys.stdout/stderr can be None."""
    if attach_console and sys.platform == "win32":
        try:
            ctypes.windll.kernel32.AttachConsole(-1)
        except Exception:
            pass

    if sys.stdout is None:
        if attach_console:
            try:
                sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)
            except Exception:
                pass
        if sys.stdout is None:
            log_dir = app_dir / "logs"
            try:
                log_dir.mkdir(parents=True, exist_ok=True)
                sys.stdout = open(log_dir / "desktop_app.log", "a", encoding="utf-8", buffering=1)
            except Exception:
                sys.stdout = open(os.devnull, "w", encoding="utf-8")

    if sys.stderr is None:
        if attach_console:
            try:
                sys.stderr = open("CONOUT$", "w", encoding="utf-8", buffering=1)
            except Exception:
                pass
        if sys.stderr is None:
            sys.stderr = sys.stdout


def _pick_free_port(preferred: int = 8501, attempts: int = 30) -> int:
    for port in range(preferred, preferred + attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.3)
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _seed_bundled_files(bundle_dir: Path, target_dir: Path) -> None:
    """Copy cached index symbol lists beside the executable only if absent."""
    for fname in ("sp500_symbols.txt", "nasdaq100_symbols.txt"):
        src = bundle_dir / fname
        dst = target_dir / fname
        if src.exists() and not dst.exists():
            try:
                shutil.copy2(src, dst)
            except Exception:
                pass


def _should_run_cli(argv: List[str]) -> bool:
    if not argv:
        return False
    cli_flags = {
        "--cli",
        "-h",
        "--help",
        "--once",
        "--backtest",
        "--sweep",
        "--asof",
        "--tf",
        "--symbols",
        "--sp500",
        "--nasdaq100",
        "--core",
        "--midsmall",
        "--refresh-universe",
        "--feed",
        "--no-liquidity",
        "--interval",
        "--closed-only",
        "--near",
        "--volume",
        "--always",
        "--provider",
        "--refresh-cache",
        "--telegram",
        "--telegram-confirm",
        "--entry",
        "--cost-bps",
        "--historical-symbols",
        "--verbose",
    }
    return any(arg.split("=", 1)[0] in cli_flags for arg in argv)


_SPLASH_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<style>
  body {
    margin: 0; background: #0e1117; color: #e5e7eb;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    display: flex; flex-direction: column; align-items: center; justify-content: center;
    height: 100vh; user-select: none;
  }
  .spinner {
    width: 38px; height: 38px; border: 3px solid #1f2937;
    border-top-color: #3b82f6; border-radius: 50%;
    animation: spin 0.9s linear infinite; margin-bottom: 16px;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  h2 { font-size: 18px; margin: 0 0 6px 0; font-weight: 600; }
  p { font-size: 13px; color: #9ca3af; margin: 0; }
</style>
</head>
<body>
  <div class="spinner"></div>
  <h2>US Tight-Coil Momentum-Breakout Screener</h2>
  <p>Starting local analytics engine...</p>
</body>
</html>
"""


def main() -> int:
    bundle_dir = _bundle_root()
    app_dir = _app_dir()
    if str(bundle_dir) not in sys.path:
        sys.path.insert(0, str(bundle_dir))
    os.chdir(app_dir)

    argv = sys.argv[1:]
    cli_mode = _should_run_cli(argv)
    _ensure_stdio(app_dir, attach_console=cli_mode)
    _seed_bundled_files(bundle_dir, app_dir)

    if cli_mode:
        cli_args = [a for a in argv if a != "--cli"]
        import screener

        return screener.main(cli_args)

    dashboard_path = bundle_dir / "dashboard.py"
    if not dashboard_path.exists():
        print(f"ERROR: Bundled dashboard.py not found at {dashboard_path}", file=sys.stderr)
        return 1

    port = _pick_free_port(8501)
    url = f"http://127.0.0.1:{port}"
    health_url = f"{url}/_stcore/health"

    # Headless server-only flag (for automated smoke tests): skip GUI window and block in server.
    if "--headless-only" in argv:
        from streamlit.web import cli as stcli

        sys.argv = [
            "streamlit",
            "run",
            str(dashboard_path),
            "--global.developmentMode=false",
            "--server.headless=true",
            "--server.address=127.0.0.1",
            f"--server.port={port}",
            "--browser.gatherUsageStats=false",
        ]
        stcli.main()
        return 0

    server_ref: dict[str, Any] = {"server": None, "loop": None, "error": None}
    server_stopped = threading.Event()

    def _run_streamlit_server() -> None:
        try:
            from streamlit import config as st_config
            from streamlit.web import bootstrap

            main_script = os.path.abspath(str(dashboard_path))
            st_config._main_script_path = main_script
            flag_options = {
                "global.developmentMode": False,
                "server.headless": True,
                "server.address": "127.0.0.1",
                "server.port": port,
                "browser.gatherUsageStats": False,
            }
            bootstrap.load_config_options(flag_options=flag_options)

            def _capture_and_skip_signals(srv: Any) -> None:
                server_ref["server"] = srv
                try:
                    server_ref["loop"] = asyncio.get_running_loop()
                except Exception:
                    server_ref["loop"] = None

            bootstrap._set_up_signal_handler = _capture_and_skip_signals
            bootstrap.run(main_script, False, [], flag_options)
        except Exception as exc:
            server_ref["error"] = str(exc)
        finally:
            server_stopped.set()

    srv_thread = threading.Thread(target=_run_streamlit_server, daemon=True, name="streamlit-server")
    srv_thread.start()

    import webview

    webview.settings["ALLOW_DOWNLOADS"] = True
    window = webview.create_window(
        "US Tight-Coil Momentum-Breakout Screener",
        html=_SPLASH_HTML,
        width=1420,
        height=900,
        min_size=(1024, 680),
        background_color="#0e1117",
    )

    def _wait_and_load(win: Any) -> None:
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            if server_ref["error"]:
                err = server_ref["error"]
                win.load_html(
                    f"<html><body style='background:#0e1117;color:#f87171;font-family:sans-serif;padding:32px'>"
                    f"<h3>Failed to start dashboard</h3><pre>{err}</pre></body></html>"
                )
                return
            try:
                with urllib.request.urlopen(health_url, timeout=1.0) as resp:
                    if resp.status == 200:
                        win.load_url(url)
                        return
            except Exception:
                time.sleep(0.25)

    try:
        webview.start(_wait_and_load, window, gui="edgechromium")
    finally:
        srv = server_ref.get("server")
        loop = server_ref.get("loop")
        if srv is not None and loop is not None:
            try:
                loop.call_soon_threadsafe(srv.stop)
            except Exception:
                pass
        server_stopped.wait(timeout=2.0)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
