from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import traceback
import urllib.request
import webbrowser
from pathlib import Path

from .browser import open_for_login
from .models import compute_urgency, render_markdown, sort_items
from .server import create_server, run_sync_platforms
from .storage import AppStorage


def _find_chromium_browser_exe() -> str | None:
    if os.name != "nt":
        return None
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        / "Microsoft"
        / "Edge"
        / "Application"
        / "msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "Microsoft"
        / "Edge"
        / "Application"
        / "msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "Google"
        / "Chrome"
        / "Application"
        / "chrome.exe",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def _open_browser_url(url: str) -> None:
    if os.name == "nt":
        exe = _find_chromium_browser_exe()
        if exe:
            try:
                subprocess.Popen(
                    [exe, f"--app={url}", "--window-size=1220,840"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except OSError:
                pass
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return
        except OSError:
            pass
    webbrowser.open(url)


def _is_server_alive(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/api/state", timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False


def _resolve_root_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    cwd = Path.cwd().resolve()
    if (cwd / "pyproject.toml").exists() and (cwd / "src" / "homework_tracker").exists():
        return cwd
    return Path(__file__).resolve().parents[2]


def _setup_windowed_stdio(root_dir: Path) -> None:
    """In PyInstaller console=False mode, stdout/stderr are None; redirect to data/app.log."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log_dir = root_dir / "data"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = open(log_dir / "app.log", "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_file
        if sys.stderr is None:
            sys.stderr = log_file
    except OSError:
        pass


def _run_browser_self_check(output_path: str | None) -> int:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=True)
        try:
            page = browser.new_page()
            page.set_content("<h1>OK</h1>")
            text = page.text_content("h1")
        finally:
            browser.close()
    msg = "BROWSER_OK" if text == "OK" else f"BROWSER_UNEXPECTED:{text}"
    if output_path:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(msg + "\n", encoding="utf-8")
    print(msg)
    return 0 if text == "OK" else 1


def _print_summary(storage: AppStorage) -> None:
    items = sort_items(storage.load_items())
    done_ids = storage.load_done_ids()
    active = [i for i in items if i.id not in done_ids]
    print(f"\n=== 未完成作业汇总（共 {len(active)} 项）===")
    if not active:
        print("当前没有待完成的作业。")
        return
    for idx, item in enumerate(active, start=1):
        _, countdown = compute_urgency(item.deadline_ts)
        print(
            f"{idx:2d}. [{item.platform_label}] {item.course_name} · {item.category} | {item.title}"
            f" | 截止: {item.deadline_text} ({countdown})"
        )
    print(f"\nMarkdown 汇总已保存至：{storage.summary_md_path}")


def main(argv: list[str] | None = None) -> int:
    root_dir = _resolve_root_dir()
    _setup_windowed_stdio(root_dir)
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = argparse.ArgumentParser(
        prog="homework-tracker",
        description="长江雨课堂 & 智慧树未完成作业本地汇总看板",
    )
    parser.add_argument("--check-browser", action="store_true", help="自检 Playwright + Edge 是否可用")
    parser.add_argument("--output", default=None, help="配合 --check-browser 将结果写入指定文件")
    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="启动本地 Web 看板（默认）")
    p_serve.add_argument("--host", default=None, help="绑定地址，默认 127.0.0.1")
    p_serve.add_argument("--port", type=int, default=None, help="监听端口，默认 8765")
    p_serve.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")

    p_sync = sub.add_parser("sync", help="直接在终端执行作业同步")
    p_sync.add_argument(
        "--platform",
        choices=["all", "yuketang", "zhihuishu"],
        default="all",
        help="要同步的平台，默认 all",
    )

    p_login = sub.add_parser("login", help="打开 Edge 完成指定平台登录并保存会话")
    p_login.add_argument("platform", choices=["yuketang", "zhihuishu"], help="目标平台")

    args = parser.parse_args(argv)
    if getattr(args, "check_browser", False):
        try:
            return _run_browser_self_check(getattr(args, "output", None))
        except Exception as exc:
            err_msg = f"BROWSER_ERROR:{exc}"
            if getattr(args, "output", None):
                out = Path(args.output)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(err_msg + "\n" + traceback.format_exc(), encoding="utf-8")
            print(err_msg)
            return 1

    cmd = args.command or "serve"
    try:
        storage = AppStorage(root_dir)
        storage.ensure_dirs()

        if cmd == "login":
            cfg = storage.load_config()
            ok, msg = open_for_login(args.platform, cfg, storage, log_cb=print)
            print(msg)
            return 0 if ok else 1

        if cmd == "sync":
            platforms = ["yuketang", "zhihuishu"] if args.platform == "all" else [args.platform]
            run_sync_platforms(storage, platforms, log_cb=print)
            _print_summary(storage)
            return 0

        # Default: serve
        host = getattr(args, "host", None)
        port = getattr(args, "port", None)
        no_browser = bool(getattr(args, "no_browser", False))
        cfg = storage.load_config()
        bind_host = host if host is not None else str(cfg.get("server_host") or "127.0.0.1")
        bind_port = port if port is not None else int(cfg.get("server_port") or 8765)
        try:
            server = create_server(storage, host=bind_host, port=bind_port)
        except OSError:
            existing_url = f"http://{bind_host}:{bind_port}"
            if _is_server_alive(existing_url):
                print(f"看板服务已在运行，已为你打开浏览器：{existing_url}")
                if not no_browser:
                    _open_browser_url(existing_url)
                return 0
            raise

        actual_host, actual_port = server.server_address[0], server.server_address[1]
        url = f"http://{actual_host}:{actual_port}"
        print(f"未完成作业汇总看板已启动：{url}")
        print("按 Ctrl+C 可停止服务。")
        if not no_browser:
            threading.Timer(0.6, lambda: _open_browser_url(url)).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n正在关闭服务...")
        finally:
            server.server_close()
        return 0
    except Exception:
        traceback.print_exc()
        if sys.stdin is not None and sys.stdin.isatty():
            try:
                input("按回车键关闭窗口...")
            except EOFError:
                pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
