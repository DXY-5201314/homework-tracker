from __future__ import annotations

import json
import sys
import threading
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .browser import open_for_login, open_persistent_context
from .collectors.yuketang import collect_yuketang
from .collectors.zhihuishu import collect_zhihuishu
from .models import (
    LOCAL_TZ,
    compute_urgency,
    render_csv,
    render_markdown,
    sort_items,
)
from .storage import ALLOWED_CONFIG_KEYS, AppStorage

def resolve_static_index() -> Path:
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            bundled = Path(meipass) / "homework_tracker" / "static" / "index.html"
            if bundled.exists():
                return bundled
    return Path(__file__).resolve().parent / "static" / "index.html"


STATIC_INDEX = resolve_static_index()


class TaskState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.status: str = "idle"
        self.action: str = ""
        self.logs: list[str] = []
        self.last_error: str = ""
        self.started_at: str = ""
        self.finished_at: str = ""

    def try_start(self, action: str) -> bool:
        with self._lock:
            if self.status == "running":
                return False
            self.status = "running"
            self.action = action
            self.logs = []
            self.last_error = ""
            self.started_at = datetime.now(LOCAL_TZ).isoformat(timespec="seconds")
            self.finished_at = ""
            return True

    def log(self, message: str) -> None:
        ts = datetime.now(LOCAL_TZ).strftime("%H:%M:%S")
        line = f"[{ts}] {message}"
        with self._lock:
            self.logs.append(line)
            if len(self.logs) > 200:
                self.logs = self.logs[-200:]

    def finish(self, error: str = "") -> None:
        with self._lock:
            self.status = "idle"
            self.last_error = error
            self.finished_at = datetime.now(LOCAL_TZ).isoformat(timespec="seconds")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": self.status,
                "action": self.action,
                "logs": list(self.logs),
                "last_error": self.last_error,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
            }


def run_sync_platforms(
    storage: AppStorage,
    platforms: list[str],
    log_cb: Any,
) -> list[dict[str, Any]]:
    config = storage.load_config()
    results_summary: list[dict[str, Any]] = []
    valid = [p for p in platforms if p in {"yuketang", "zhihuishu"}]
    if not valid:
        raise ValueError("未指定有效平台（支持 yuketang / zhihuishu）。")

    with open_persistent_context(storage, config, log_cb=log_cb, headless=False) as context:
        for plat in valid:
            if plat == "yuketang":
                res = collect_yuketang(context, config, storage, log_cb)
            else:
                res = collect_zhihuishu(context, config, storage, log_cb)
            storage.save_platform_result(res)
            results_summary.append(
                {"platform": plat, "ok": res.ok, "message": res.message, "items_count": len(res.items)}
            )

    items = storage.load_items()
    done_ids = storage.load_done_ids()
    storage.write_summary_md(render_markdown(items, done_ids=done_ids, include_done=False))
    return results_summary


def build_state_payload(storage: AppStorage, task_state: TaskState) -> dict[str, Any]:
    now_ts = int(datetime.now(LOCAL_TZ).timestamp())
    config = storage.load_config()
    store = storage.load_store()
    done_ids = storage.load_done_ids()
    items = sort_items(storage.load_items(), now_ts=now_ts)

    enriched_items: list[dict[str, Any]] = []
    stats = {
        "total": 0,
        "overdue": 0,
        "urgent_24h": 0,
        "soon_3d": 0,
        "yuketang": 0,
        "zhihuishu": 0,
        "done_local": 0,
    }
    for item in items:
        code, countdown = compute_urgency(item.deadline_ts, now_ts=now_ts)
        is_done = item.id in done_ids
        d = item.to_dict()
        d["urgency"] = code
        d["countdown"] = countdown
        d["done_local"] = is_done
        enriched_items.append(d)

        if is_done:
            stats["done_local"] += 1
        else:
            stats["total"] += 1
            if code == "overdue":
                stats["overdue"] += 1
            elif code == "urgent_24h":
                stats["urgent_24h"] += 1
            elif code == "soon_3d":
                stats["soon_3d"] += 1
            if item.platform == "yuketang":
                stats["yuketang"] += 1
            elif item.platform == "zhihuishu":
                stats["zhihuishu"] += 1

    return {
        "config": config,
        "items": enriched_items,
        "done_ids": sorted(done_ids),
        "meta": store.get("meta") or {},
        "task": task_state.snapshot(),
        "stats": stats,
    }


def create_server(
    storage: AppStorage,
    host: str | None = None,
    port: int | None = None,
) -> ThreadingHTTPServer:
    cfg = storage.load_config()
    bind_host = host if host is not None else str(cfg.get("server_host") or "127.0.0.1")
    bind_port = port if port is not None else int(cfg.get("server_port") or 8765)
    task_state = TaskState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return  # Keep terminal clean

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            body = self.rfile.read(length)
            data = json.loads(body.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                if not STATIC_INDEX.exists():
                    self._send_json({"error": "index.html not found"}, status=404)
                    return
                html = STATIC_INDEX.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if path == "/api/state":
                self._send_json(build_state_payload(storage, task_state))
                return

            if path == "/api/export":
                fmt = (qs.get("format", ["markdown"])[0] or "markdown").lower()
                include_done = qs.get("include_done", ["0"])[0] in {"1", "true", "yes"}
                items = storage.load_items()
                done_ids = storage.load_done_ids()
                stamp = datetime.now(LOCAL_TZ).strftime("%Y%m%d_%H%M")
                if fmt in {"md", "markdown"}:
                    content = render_markdown(items, done_ids=done_ids, include_done=include_done).encode("utf-8")
                    ctype = "text/markdown; charset=utf-8"
                    fname = f"homework_summary_{stamp}.md"
                elif fmt == "csv":
                    filtered = [i for i in items if include_done or i.id not in done_ids]
                    content = render_csv(filtered, done_ids=done_ids).encode("utf-8")
                    ctype = "text/csv; charset=utf-8"
                    fname = f"homework_summary_{stamp}.csv"
                elif fmt == "json":
                    filtered = [i.to_dict() for i in sort_items(items) if include_done or i.id not in done_ids]
                    content = json.dumps(filtered, ensure_ascii=False, indent=2).encode("utf-8")
                    ctype = "application/json; charset=utf-8"
                    fname = f"homework_summary_{stamp}.json"
                else:
                    self._send_json({"error": f"不支持的导出格式：{fmt}"}, status=400)
                    return

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

            self._send_json({"error": "Not found"}, status=404)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "JSON 请求体无效"}, status=400)
                return

            if path == "/api/done":
                item_id = str(body.get("id") or "").strip()
                if not item_id:
                    self._send_json({"error": "缺少 id"}, status=400)
                    return
                done = bool(body.get("done", True))
                done_ids = storage.set_done(item_id, done)
                self._send_json({"ok": True, "done_ids": done_ids})
                return

            if path == "/api/config":
                updates = {k: v for k, v in body.items() if k in ALLOWED_CONFIG_KEYS}
                try:
                    new_cfg = storage.save_config(updates)
                except Exception as exc:
                    self._send_json({"error": f"保存配置失败：{exc}"}, status=400)
                    return
                self._send_json({"ok": True, "config": new_cfg})
                return

            if path == "/api/login":
                platform = str(body.get("platform") or "").strip()
                if platform not in {"yuketang", "zhihuishu"}:
                    self._send_json({"error": "无效的平台名称"}, status=400)
                    return
                if not task_state.try_start(f"login:{platform}"):
                    self._send_json({"error": "当前已有任务正在运行，请等待完成。"}, status=409)
                    return

                def _worker() -> None:
                    err = ""
                    try:
                        cfg_now = storage.load_config()
                        ok, msg = open_for_login(platform, cfg_now, storage, log_cb=task_state.log)
                        task_state.log(msg)
                        if not ok:
                            err = msg
                    except Exception as exc:
                        err = str(exc)
                        task_state.log(f"登录流程异常：{exc}")
                    finally:
                        task_state.finish(error=err)

                threading.Thread(target=_worker, daemon=True).start()
                self._send_json({"ok": True, "started": True})
                return

            if path == "/api/sync":
                platforms = body.get("platforms")
                if not isinstance(platforms, list) or not platforms:
                    platforms = ["yuketang", "zhihuishu"]
                valid = [str(p) for p in platforms if str(p) in {"yuketang", "zhihuishu"}]
                if not valid:
                    self._send_json({"error": "无效的平台列表"}, status=400)
                    return
                if not task_state.try_start("sync:" + ",".join(valid)):
                    self._send_json({"error": "当前已有任务正在运行，请等待完成。"}, status=409)
                    return

                def _sync_worker() -> None:
                    err = ""
                    try:
                        task_state.log(f"开始同步：{', '.join(valid)}")
                        run_sync_platforms(storage, valid, log_cb=task_state.log)
                        task_state.log("全部同步任务已完成。")
                    except Exception as exc:
                        err = str(exc)
                        task_state.log(f"同步出错：{exc}")
                    finally:
                        task_state.finish(error=err)

                threading.Thread(target=_sync_worker, daemon=True).start()
                self._send_json({"ok": True, "started": True})
                return

            if path == "/api/shutdown":
                self._send_json({"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            self._send_json({"error": "Not found"}, status=404)

    return ThreadingHTTPServer((bind_host, bind_port), Handler)
