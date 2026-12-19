from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

LOCAL_TZ = timezone(timedelta(hours=8))

PLATFORM_LABELS = {
    "yuketang": "长江雨课堂",
    "zhihuishu": "智慧树",
}

URGENCY_LABELS = {
    "overdue": "已逾期",
    "urgent_24h": "24小时内紧急",
    "soon_3d": "3天内截止",
    "normal": "后续作业",
    "no_deadline": "无明确截止时间",
}

URGENCY_ORDER = ["overdue", "urgent_24h", "soon_3d", "normal", "no_deadline"]


@dataclass
class HomeworkItem:
    id: str
    platform: str
    platform_label: str
    course_name: str
    course_id: str
    title: str
    category: str
    status: str
    deadline_ts: int | None
    deadline_text: str
    url: str
    extra: dict[str, Any] = field(default_factory=dict)
    fetched_at: str = field(
        default_factory=lambda: datetime.now(LOCAL_TZ).isoformat(timespec="seconds")
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HomeworkItem":
        platform = str(data.get("platform") or "")
        return cls(
            id=str(data.get("id") or make_item_id(platform, data.get("course_id", ""), "", data.get("title", ""))),
            platform=platform,
            platform_label=str(data.get("platform_label") or PLATFORM_LABELS.get(platform, platform)),
            course_name=str(data.get("course_name") or "未命名课程"),
            course_id=str(data.get("course_id") or ""),
            title=str(data.get("title") or "未命名任务"),
            category=str(data.get("category") or "作业"),
            status=str(data.get("status") or "未完成"),
            deadline_ts=int(data["deadline_ts"]) if isinstance(data.get("deadline_ts"), (int, float)) else None,
            deadline_text=str(data.get("deadline_text") or "无明确截止时间"),
            url=str(data.get("url") or ""),
            extra=data.get("extra") if isinstance(data.get("extra"), dict) else {},
            fetched_at=str(data.get("fetched_at") or datetime.now(LOCAL_TZ).isoformat(timespec="seconds")),
        )


@dataclass
class SyncResult:
    platform: str
    ok: bool
    message: str
    courses_count: int = 0
    items: list[HomeworkItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    debug_file: str = ""
    synced_at: str = field(
        default_factory=lambda: datetime.now(LOCAL_TZ).isoformat(timespec="seconds")
    )


def make_item_id(platform: str, course_id: str, raw_id: str, title: str) -> str:
    raw = f"{platform}|{course_id}|{raw_id}|{title.strip()}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _format_local_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=LOCAL_TZ).strftime("%Y-%m-%d %H:%M")


_FULL_DATE_RE = re.compile(
    r"(?P<y>20\d{2})\s*[-/.年]\s*(?P<m>\d{1,2})\s*[-/.月]\s*(?P<d>\d{1,2})\s*日?"
    r"(?:[T\s]+(?P<H>\d{1,2})\s*:\s*(?P<M>\d{1,2})(?:\s*:\s*(?P<S>\d{1,2}))?)?"
)
_CN_MONTH_DAY_RE = re.compile(
    r"(?P<m>\d{1,2})\s*月\s*(?P<d>\d{1,2})\s*日"
    r"(?:\s+(?P<H>\d{1,2})\s*:\s*(?P<M>\d{1,2})(?:\s*:\s*(?P<S>\d{1,2}))?)?"
)
_RANGE_SEP_RE = re.compile(r"[~～至到—–]|\s-\s")


def _build_dt_ts(
    year: int, month: int, day: int, hour: int = 23, minute: int = 59, second: int = 0
) -> int | None:
    try:
        dt = datetime(year, month, day, hour, minute, second, tzinfo=LOCAL_TZ)
    except ValueError:
        return None
    return int(dt.timestamp())


def _parse_single_datetime_str(text: str, now_dt: datetime) -> int | None:
    s = text.strip()
    if not s:
        return None

    # ISO 8601 with explicit timezone (e.g. Z or +08:00)
    if re.search(r"(Z|[+-]\d{2}:\d{2})$", s):
        try:
            iso = s[:-1] + "+00:00" if s.endswith("Z") else s
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=LOCAL_TZ)
            return int(dt.timestamp())
        except ValueError:
            pass

    full_matches = list(_FULL_DATE_RE.finditer(s))
    if full_matches:
        m = full_matches[-1]
        y = int(m.group("y"))
        mo = int(m.group("m"))
        d = int(m.group("d"))
        H = int(m.group("H")) if m.group("H") is not None else 23
        M = int(m.group("M")) if m.group("M") is not None else 59
        S = int(m.group("S")) if m.group("S") is not None else 0
        return _build_dt_ts(y, mo, d, H, M, S)

    md_matches = list(_CN_MONTH_DAY_RE.finditer(s))
    if md_matches:
        m = md_matches[-1]
        mo = int(m.group("m"))
        d = int(m.group("d"))
        H = int(m.group("H")) if m.group("H") is not None else 23
        M = int(m.group("M")) if m.group("M") is not None else 59
        S = int(m.group("S")) if m.group("S") is not None else 0
        ts = _build_dt_ts(now_dt.year, mo, d, H, M, S)
        if ts is not None:
            # If the date is more than 6 months in the past, assume next year.
            if now_dt.timestamp() - ts > 180 * 86400:
                ts_next = _build_dt_ts(now_dt.year + 1, mo, d, H, M, S)
                if ts_next is not None:
                    return ts_next
            return ts

    return None


def parse_deadline(value: Any, now: int | float | datetime | None = None) -> tuple[int | None, str]:
    """Parse timestamps or localized Chinese deadline strings into (epoch_seconds, display_text)."""
    if value is None:
        return None, "无明确截止时间"

    if now is None:
        now_dt = datetime.now(LOCAL_TZ)
    elif isinstance(now, datetime):
        now_dt = now if now.tzinfo else now.replace(tzinfo=LOCAL_TZ)
    else:
        now_dt = datetime.fromtimestamp(float(now), tz=LOCAL_TZ)

    # Numeric epoch seconds / milliseconds
    if isinstance(value, bool):
        return None, "无明确截止时间"
    if isinstance(value, (int, float)):
        num = float(value)
        if num <= 0:
            return None, "无明确截止时间"
        if num >= 1e12:
            ts = int(num / 1000)
        elif num >= 1e9:
            ts = int(num)
        else:
            return None, "无明确截止时间"
        return ts, _format_local_ts(ts)

    text = str(value).strip()
    if not text or text in {"0", "无", "不限", "无截止时间", "长期有效", "永久有效", "-", "--"}:
        return None, "无明确截止时间"

    # Numeric string epoch
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return parse_deadline(float(text), now=now_dt)

    # If a range separator sits between two dates, prefer the right-hand (end) segment.
    parts = _RANGE_SEP_RE.split(text)
    if len(parts) >= 2:
        right = parts[-1].strip()
        right_ts = _parse_single_datetime_str(right, now_dt)
        if right_ts is not None:
            return right_ts, _format_local_ts(right_ts)

    ts = _parse_single_datetime_str(text, now_dt)
    if ts is not None:
        return ts, _format_local_ts(ts)

    return None, text if len(text) <= 40 else "无明确截止时间"


def _format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days > 0:
        return f"{days} 天 {hours} 小时" if hours else f"{days} 天"
    if hours > 0:
        return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"
    return f"{max(1, minutes)} 分钟"


def compute_urgency(deadline_ts: int | None, now_ts: int | None = None) -> tuple[str, str]:
    if deadline_ts is None:
        return "no_deadline", "无明确截止时间"
    if now_ts is None:
        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
    diff = int(deadline_ts) - int(now_ts)
    if diff < 0:
        return "overdue", f"已逾期 {_format_duration(-diff)}"
    if diff <= 86400:
        return "urgent_24h", f"剩余 {_format_duration(diff)}"
    if diff <= 3 * 86400:
        return "soon_3d", f"剩余 {_format_duration(diff)}"
    return "normal", f"剩余 {_format_duration(diff)}"


def sort_items(items: list[HomeworkItem], now_ts: int | None = None) -> list[HomeworkItem]:
    _ = now_ts  # Kept for signature clarity/future customization
    return sorted(
        items,
        key=lambda item: (
            0 if item.deadline_ts is not None else 1,
            item.deadline_ts if item.deadline_ts is not None else 0,
            item.platform,
            item.course_name,
            item.title,
        ),
    )


def render_markdown(
    items: list[HomeworkItem],
    done_ids: set[str] | None = None,
    include_done: bool = False,
    now_ts: int | None = None,
) -> str:
    done = done_ids or set()
    if now_ts is None:
        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
    now_str = datetime.fromtimestamp(now_ts, tz=LOCAL_TZ).strftime("%Y-%m-%d %H:%M")

    filtered = [i for i in sort_items(items, now_ts) if include_done or i.id not in done]
    buckets: dict[str, list[tuple[HomeworkItem, str]]] = {k: [] for k in URGENCY_ORDER}
    for item in filtered:
        code, countdown = compute_urgency(item.deadline_ts, now_ts)
        buckets[code].append((item, countdown))

    yk_count = sum(1 for i in filtered if i.platform == "yuketang")
    zhs_count = sum(1 for i in filtered if i.platform == "zhihuishu")

    lines = [
        "# 未完成作业汇总",
        "",
        f"> 生成时间：{now_str}",
        f"> 共计 **{len(filtered)}** 项（长江雨课堂 {yk_count} 项 / 智慧树 {zhs_count} 项）",
        "",
    ]

    if not filtered:
        lines.append("当前没有待完成的作业。")
        return "\n".join(lines) + "\n"

    for code in URGENCY_ORDER:
        entries = buckets[code]
        if not entries:
            continue
        lines.append(f"## {URGENCY_LABELS[code]}（{len(entries)}）")
        lines.append("")
        for item, countdown in entries:
            mark = "x" if item.id in done else " "
            deadline_part = (
                f"{item.deadline_text}（{countdown}）"
                if item.deadline_ts is not None
                else item.deadline_text
            )
            title_part = f"[{item.title}]({item.url})" if item.url else item.title
            lines.append(
                f"- [{mark}] **[{item.platform_label}]** {item.course_name} · {item.category}：{title_part}"
                f" — 截止：{deadline_part} · 状态：{item.status}"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_csv(
    items: list[HomeworkItem],
    done_ids: set[str] | None = None,
    now_ts: int | None = None,
) -> str:
    done = done_ids or set()
    if now_ts is None:
        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM for Excel on Windows
    writer = csv.writer(buf)
    writer.writerow(
        ["紧急程度", "平台", "课程名称", "类型", "作业标题", "状态", "截止时间", "倒计时", "本地已勾选", "链接"]
    )
    for item in sort_items(items, now_ts):
        code, countdown = compute_urgency(item.deadline_ts, now_ts)
        writer.writerow(
            [
                URGENCY_LABELS[code],
                item.platform_label,
                item.course_name,
                item.category,
                item.title,
                item.status,
                item.deadline_text,
                countdown,
                "是" if item.id in done else "否",
                item.url,
            ]
        )
    return buf.getvalue()
