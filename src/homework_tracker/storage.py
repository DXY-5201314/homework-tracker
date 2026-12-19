from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .models import HomeworkItem, SyncResult

DEFAULT_CONFIG: dict[str, Any] = {
    "yuketang_base_url": "https://changjiang.yuketang.cn",
    "zhihuishu_home_url": "https://onlineweb.zhihuishu.com/onlinestuh5",
    "browser_channel": "msedge",
    "login_timeout_seconds": 240,
    "include_overdue": True,
    "include_exams": True,
    "include_video_tasks": False,
    "server_host": "127.0.0.1",
    "server_port": 8765,
}

ALLOWED_CONFIG_KEYS = set(DEFAULT_CONFIG.keys())

_SENSITIVE_KEY_RE = re.compile(r"cookie|token|password|secret|auth|session", re.IGNORECASE)


def sanitize_debug_payload(obj: Any, _depth: int = 0) -> Any:
    """Recursively strip potentially sensitive keys before saving debug snapshots."""
    if _depth > 8:
        return "<truncated>"
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _SENSITIVE_KEY_RE.search(ks):
                cleaned[ks] = "<redacted>"
            else:
                cleaned[ks] = sanitize_debug_payload(v, _depth + 1)
        return cleaned
    if isinstance(obj, list):
        return [sanitize_debug_payload(x, _depth + 1) for x in obj[:100]]
    if isinstance(obj, str) and len(obj) > 500:
        return obj[:500] + "...<truncated>"
    return obj


class AppStorage:
    def __init__(self, root_dir: Path | str):
        self.root_dir = Path(root_dir).resolve()
        self.config_path = self.root_dir / "config.json"
        self.data_dir = self.root_dir / "data"
        self.store_path = self.data_dir / "homework.json"
        self.done_path = self.data_dir / "done_ids.json"
        self.profile_dir = self.data_dir / "browser_profile"
        self.debug_dir = self.data_dir / "debug"
        self.summary_md_path = self.data_dir / "summary.md"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.debug_dir.mkdir(parents=True, exist_ok=True)

    def load_config(self) -> dict[str, Any]:
        cfg = dict(DEFAULT_CONFIG)
        if self.config_path.exists():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for k, v in loaded.items():
                        if k in ALLOWED_CONFIG_KEYS:
                            cfg[k] = v
            except (OSError, json.JSONDecodeError):
                pass
        return cfg

    def save_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        cfg = self.load_config()
        for k, v in updates.items():
            if k not in ALLOWED_CONFIG_KEYS:
                continue
            if k in {"yuketang_base_url", "zhihuishu_home_url", "browser_channel", "server_host"}:
                cfg[k] = str(v).strip().rstrip("/") if k.endswith("_url") else str(v).strip()
            elif k in {"login_timeout_seconds", "server_port"}:
                cfg[k] = int(v)
            elif k in {"include_overdue", "include_exams", "include_video_tasks"}:
                cfg[k] = bool(v)
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return cfg

    def load_store(self) -> dict[str, Any]:
        default_store: dict[str, Any] = {"items": [], "meta": {}}
        if not self.store_path.exists():
            return default_store
        try:
            data = json.loads(self.store_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {
                    "items": data.get("items") if isinstance(data.get("items"), list) else [],
                    "meta": data.get("meta") if isinstance(data.get("meta"), dict) else {},
                }
        except (OSError, json.JSONDecodeError):
            pass
        return default_store

    def save_store(self, store: dict[str, Any]) -> None:
        self.ensure_dirs()
        self.store_path.write_text(
            json.dumps(store, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def save_platform_result(self, result: SyncResult) -> dict[str, Any]:
        store = self.load_store()
        existing_items = [
            item for item in store["items"] if isinstance(item, dict) and item.get("platform") != result.platform
        ]
        if result.ok:
            new_items = [i.to_dict() for i in result.items]
            store["items"] = existing_items + new_items
        meta = dict(store.get("meta") or {})
        meta[result.platform] = {
            "ok": result.ok,
            "message": result.message,
            "courses_count": result.courses_count,
            "items_count": len(result.items),
            "warnings": result.warnings,
            "debug_file": result.debug_file,
            "synced_at": result.synced_at,
        }
        store["meta"] = meta
        self.save_store(store)
        return store

    def load_items(self) -> list[HomeworkItem]:
        store = self.load_store()
        items: list[HomeworkItem] = []
        for raw in store["items"]:
            if isinstance(raw, dict):
                items.append(HomeworkItem.from_dict(raw))
        return items

    def load_done_ids(self) -> set[str]:
        if not self.done_path.exists():
            return set()
        try:
            data = json.loads(self.done_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return {str(x) for x in data}
        except (OSError, json.JSONDecodeError):
            pass
        return set()

    def set_done(self, item_id: str, done: bool) -> list[str]:
        self.ensure_dirs()
        done_ids = self.load_done_ids()
        if done:
            done_ids.add(str(item_id))
        else:
            done_ids.discard(str(item_id))
        result = sorted(done_ids)
        self.done_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return result

    def save_debug_snapshot(self, name: str, payload: Any) -> str:
        self.ensure_dirs()
        safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", name).strip("_") or "snapshot"
        path = self.debug_dir / f"{safe_name}.json"
        sanitized = sanitize_debug_payload(payload)
        path.write_text(json.dumps(sanitized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return str(path)

    def write_summary_md(self, content: str) -> str:
        self.ensure_dirs()
        self.summary_md_path.write_text(content, encoding="utf-8")
        return str(self.summary_md_path)
