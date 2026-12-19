from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any, Callable

from playwright.sync_api import BrowserContext, Page

from ..browser import get_primary_page, wait_for_yuketang_login
from ..models import LOCAL_TZ, HomeworkItem, SyncResult, make_item_id, parse_deadline
from ..storage import AppStorage

LogFn = Callable[[str], None]

_DONE_STATUS_WORDS = {
    "finished",
    "completed",
    "submitted",
    "done",
    "graded",
    "passed",
    "已完成",
    "已提交",
    "已批改",
    "已交",
    "已交卷",
    "已阅",
    "已作答",
    "互评完成",
}
_UNDONE_STATUS_WORDS = {
    "unfinished",
    "uncompleted",
    "unsubmitted",
    "pending",
    "todo",
    "doing",
    "in_progress",
    "未完成",
    "未提交",
    "未作答",
    "进行中",
    "待提交",
    "待完成",
    "未开始",
    "未交",
    "补交",
}
_HOMEWORK_TITLE_RE = re.compile(r"作业|测验|测试|考试|练习|主观题|客观题|互评|试卷|随堂|习题|quiz|homework|exam", re.IGNORECASE)
_EXAM_TITLE_RE = re.compile(r"考试|期中|期末|试卷|测验|随堂测|测试|exam|quiz", re.IGNORECASE)
_DONE_TEXT_RE = re.compile(r"已完成|已提交|已批改|已交卷|已作答|已阅|完成率\s*100%")
_UNDONE_TEXT_RE = re.compile(r"未完成|未提交|未作答|待提交|待完成|未开始|进行中|未交|去完成|开始作答|继续作答")


def _extract_course_list(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("list", "courses", "classroom_list", "items"):
            val = data.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def parse_yuketang_courses(payload: dict[str, Any], include_archived: bool = False) -> list[dict[str, Any]]:
    raw_courses = _extract_course_list(payload)
    courses: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for row in raw_courses:
        course_info = row.get("course") if isinstance(row.get("course"), dict) else {}
        teacher_info = row.get("teacher") if isinstance(row.get("teacher"), dict) else {}
        cid = row.get("classroom_id") or row.get("id") or course_info.get("classroom_id")
        if not cid:
            continue
        cid_str = str(cid)
        if cid_str in seen_ids:
            continue
        archived = bool(row.get("is_archive") or row.get("archived") or row.get("is_archived") or False)
        if archived and not include_archived:
            continue
        name = (
            course_info.get("name")
            or row.get("course_name")
            or row.get("name")
            or row.get("classroom_name")
            or f"课程 {cid_str}"
        )
        teacher = teacher_info.get("name") or row.get("teacher_name") or ""
        courses.append(
            {
                "classroom_id": cid_str,
                "course_name": str(name).strip(),
                "teacher_name": str(teacher).strip(),
                "archived": archived,
            }
        )
        seen_ids.add(cid_str)
    return courses


def _classify_yuketang_category(act_type: int | None, title: str, raw: dict[str, Any]) -> str | None:
    # Known Yuketang learn-log activity types:
    # 15 = announcement, 14 = lesson/PPT, 2 = slide/courseware, 17 = video
    # 4/5/6/19/20/21 = homework / exercise / exam / discussion / quiz variants
    if act_type == 15:
        return None
    if act_type == 17:
        return "视频/课件"
    if _EXAM_TITLE_RE.search(title):
        if "考试" in title or "期中" in title or "期末" in title or "试卷" in title or "exam" in title.lower():
            return "考试"
        return "测验"
    if act_type in {4, 5, 6, 19, 20, 21}:
        return "作业"
    has_hw_fields = any(
        raw.get(k) not in (None, "", 0)
        for k in ("homework_id", "problem_set_id", "exam_id", "quiz_id", "deadline", "end_time", "submit_deadline")
    )
    if _HOMEWORK_TITLE_RE.search(title) or (has_hw_fields and act_type not in {2, 14}):
        return "作业"
    if act_type in {2, 14}:
        return None
    return None


def _is_yuketang_item_completed(raw: dict[str, Any]) -> tuple[bool, str]:
    # Explicit boolean flags
    for key in ("is_finished", "is_complete", "finished", "submitted", "has_submitted", "is_submit", "is_done"):
        if key in raw and raw[key] is not None:
            val = raw[key]
            if isinstance(val, bool):
                return (True, "已完成") if val else (False, "未完成")
            if isinstance(val, (int, float)):
                return (True, "已完成") if int(val) == 1 else (False, "未完成")

    # Explicit status text fields
    for key in ("user_status", "complete_status", "submit_status", "status_text", "status_label", "state_text"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            norm = val.strip().lower()
            if norm in _DONE_STATUS_WORDS or any(w in norm for w in ("已完成", "已提交", "已批改", "已交卷")):
                return True, val.strip()
            if norm in _UNDONE_STATUS_WORDS or any(w in norm for w in ("未完成", "未提交", "未作答", "进行中", "待提交")):
                return False, val.strip()

    # Numeric count vs total (e.g. finished problem count / total problem count)
    for done_key, total_key in (
        ("completed_count", "total_count"),
        ("finish_count", "total_count"),
        ("done_count", "problem_count"),
        ("count", "total"),
    ):
        done_val = raw.get(done_key)
        total_val = raw.get(total_key)
        if isinstance(done_val, (int, float)) and isinstance(total_val, (int, float)) and total_val > 0:
            if done_val >= total_val:
                return True, f"已完成（{int(done_val)}/{int(total_val)}）"
            return False, f"进行中（{int(done_val)}/{int(total_val)}）"

    # Numeric completion ratio
    for key in ("completion", "progress", "rate"):
        val = raw.get(key)
        if isinstance(val, (int, float)):
            if val >= 100 or (0 < val <= 1 and float(val) >= 0.999 and key == "completion"):
                return True, "已完成"
            if val > 0:
                pct = int(val * 100) if val <= 1 else int(val)
                return False, f"进行中（{pct}%）"

    # Generic status field (be careful: 0 often means unfinished or not-started)
    status = raw.get("status")
    if isinstance(status, str) and status.strip():
        norm = status.strip().lower()
        if norm in _DONE_STATUS_WORDS:
            return True, status.strip()
        if norm in _UNDONE_STATUS_WORDS:
            return False, status.strip()

    return False, "未完成（待核实）"


def parse_yuketang_activities(
    activities: list[dict[str, Any]],
    course: dict[str, Any],
    base_url: str,
    include_exams: bool = True,
    include_video_tasks: bool = False,
    include_overdue: bool = True,
    now_ts: int | None = None,
) -> list[HomeworkItem]:
    if now_ts is None:
        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
    base = base_url.rstrip("/")
    cid = str(course.get("classroom_id") or "")
    course_name = str(course.get("course_name") or f"课程 {cid}")
    items: list[HomeworkItem] = []

    for raw in activities:
        if not isinstance(raw, dict):
            continue
        act_type_raw = raw.get("type") if raw.get("type") is not None else raw.get("actype")
        try:
            act_type = int(act_type_raw) if act_type_raw is not None else None
        except (TypeError, ValueError):
            act_type = None

        title = str(
            raw.get("title")
            or raw.get("name")
            or raw.get("courseware_name")
            or raw.get("homework_name")
            or ""
        ).strip()
        if not title:
            continue

        category = _classify_yuketang_category(act_type, title, raw)
        if category is None:
            continue
        if category == "视频/课件" and not include_video_tasks:
            continue
        if category == "考试" and not include_exams:
            continue

        is_done, status_text = _is_yuketang_item_completed(raw)
        if is_done:
            continue

        deadline_raw = None
        for key in ("deadline", "end_time", "submit_deadline", "finish_time", "limit_time", "due_time", "endTime"):
            val = raw.get(key)
            if val not in (None, "", 0, "0"):
                deadline_raw = val
                break
        deadline_ts, deadline_text = parse_deadline(deadline_raw, now=now_ts)

        if not include_overdue and deadline_ts is not None and deadline_ts < now_ts:
            continue

        raw_id = str(
            raw.get("courseware_id")
            or raw.get("homework_id")
            or raw.get("problem_set_id")
            or raw.get("exam_id")
            or raw.get("id")
            or ""
        )
        url = f"{base}/v2/web/studentLog/{cid}" if cid else f"{base}/v2/web/index"
        if isinstance(raw.get("url"), str) and raw["url"].startswith("http"):
            url = raw["url"]

        items.append(
            HomeworkItem(
                id=make_item_id("yuketang", cid, raw_id, title),
                platform="yuketang",
                platform_label="长江雨课堂",
                course_name=course_name,
                course_id=cid,
                title=title,
                category=category,
                status=status_text,
                deadline_ts=deadline_ts,
                deadline_text=deadline_text,
                url=url,
                extra={"type": act_type, "raw_id": raw_id, "source": "api"},
            )
        )
    return items


def parse_yuketang_dom_rows(
    rows: list[dict[str, Any]],
    course: dict[str, Any],
    base_url: str,
    include_exams: bool = True,
    include_overdue: bool = True,
    now_ts: int | None = None,
) -> list[HomeworkItem]:
    if now_ts is None:
        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
    base = base_url.rstrip("/")
    cid = str(course.get("classroom_id") or "")
    course_name = str(course.get("course_name") or f"课程 {cid}")
    items: list[HomeworkItem] = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if not lines:
            continue

        # Must look like homework/quiz/exam
        if not _HOMEWORK_TITLE_RE.search(text) and "截止" not in text:
            continue

        has_done = bool(_DONE_TEXT_RE.search(text))
        has_undone = bool(_UNDONE_TEXT_RE.search(text))
        if has_done and not has_undone:
            continue

        category = "测验" if ("测验" in text or "测试" in text) else ("考试" if ("考试" in text or "期中" in text or "期末" in text) else "作业")
        if category == "考试" and not include_exams:
            continue

        title = lines[0][:80]
        if title in {"作业", "测验", "考试", "练习"} and len(lines) > 1:
            title = lines[1][:80]

        deadline_ts, deadline_text = parse_deadline(text, now=now_ts)
        if not include_overdue and deadline_ts is not None and deadline_ts < now_ts:
            continue

        href = str(row.get("href") or "")
        if href.startswith("/"):
            url = f"{base}{href}"
        elif href.startswith("http"):
            url = href
        else:
            url = f"{base}/v2/web/studentLog/{cid}" if cid else f"{base}/v2/web/index"

        status = "未完成"
        m = _UNDONE_TEXT_RE.search(text)
        if m:
            status = m.group(0)

        items.append(
            HomeworkItem(
                id=make_item_id("yuketang", cid, "dom", title),
                platform="yuketang",
                platform_label="长江雨课堂",
                course_name=course_name,
                course_id=cid,
                title=title,
                category=category,
                status=status,
                deadline_ts=deadline_ts,
                deadline_text=deadline_text,
                url=url,
                extra={"source": "dom"},
            )
        )
    return items


def _fetch_json_in_page(page: Page, path: str, classroom_id: str | None = None) -> dict[str, Any] | None:
    try:
        res = page.evaluate(
            """async ({ path, cid }) => {
                for (const xtbz of ['ykt', 'cloud']) {
                    const headers = { 'xtbz': xtbz };
                    if (cid) headers['classroom-id'] = String(cid);
                    try {
                        const r = await fetch(path, { credentials: 'include', headers });
                        if (!r.ok) continue;
                        const data = await r.json();
                        if (data && (data.errcode === 0 || data.code === 0 || data.data)) {
                            return { ok: true, xtbz, data };
                        }
                    } catch (e) {}
                }
                return { ok: false, data: null };
            }""",
            {"path": path, "cid": classroom_id},
        )
        if isinstance(res, dict) and res.get("ok") and isinstance(res.get("data"), dict):
            return res["data"]
    except Exception:
        pass
    return None


def _extract_dom_rows(page: Page) -> list[dict[str, Any]]:
    try:
        rows = page.evaluate(
            """() => {
                const selectors = [
                    '.activity-info',
                    '.lesson-item',
                    '.log-item',
                    '.el-card',
                    '[class*="activity"]',
                    '[class*="homework"]',
                    'li'
                ];
                const seen = new Set();
                const out = [];
                for (const sel of selectors) {
                    const els = document.querySelectorAll(sel);
                    for (const el of els) {
                        const text = (el.innerText || '').trim();
                        if (text.length < 6 || text.length > 400) continue;
                        if (!/(作业|测验|测试|考试|练习|截止|未完成|未提交|已完成)/.test(text)) continue;
                        if (seen.has(text)) continue;
                        seen.add(text);
                        const a = el.querySelector('a[href]');
                        out.push({ text, href: a ? a.getAttribute('href') : '' });
                    }
                    if (out.length >= 25) break;
                }
                return out.slice(0, 80);
            }"""
        )
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def _extract_activities_from_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    data = payload.get("data")
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("activities", "list", "items", "logs"):
            val = data.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def collect_yuketang(
    context: BrowserContext,
    config: dict[str, Any],
    storage: AppStorage,
    log_cb: LogFn,
) -> SyncResult:
    base_url = str(config.get("yuketang_base_url") or "https://changjiang.yuketang.cn").rstrip("/")
    timeout = int(config.get("login_timeout_seconds") or 240)
    include_exams = bool(config.get("include_exams", True))
    include_video_tasks = bool(config.get("include_video_tasks", False))
    include_overdue = bool(config.get("include_overdue", True))
    warnings: list[str] = []

    page = get_primary_page(context)
    index_url = f"{base_url}/v2/web/index"
    log_cb(f"[长江雨课堂] 正在打开 {index_url} ...")
    try:
        page.goto(index_url, wait_until="domcontentloaded", timeout=45000)
        time.sleep(1.5)
    except Exception as exc:
        return SyncResult(
            platform="yuketang",
            ok=False,
            message=f"打开长江雨课堂失败：{exc}",
            warnings=[str(exc)],
        )

    if not wait_for_yuketang_login(page, timeout, log_cb):
        return SyncResult(
            platform="yuketang",
            ok=False,
            message="长江雨课堂未完成登录，已跳过同步。",
        )

    courses_payload = _fetch_json_in_page(page, "/v2/api/web/courses/list?identity=2")
    if not courses_payload:
        return SyncResult(
            platform="yuketang",
            ok=False,
            message="无法获取长江雨课堂课程列表，请检查学校域名配置或稍后重试。",
        )

    courses = parse_yuketang_courses(courses_payload)
    log_cb(f"[长江雨课堂] 共获取到 {len(courses)} 门在修课程。")

    all_items: list[HomeworkItem] = []
    debug_snapshot: dict[str, Any] = {
        "base_url": base_url,
        "courses_count": len(courses),
        "courses": courses,
        "sample_activities": [],
        "dom_fallback_used": False,
    }

    for idx, course in enumerate(courses, start=1):
        cid = course["classroom_id"]
        cname = course["course_name"]
        log_cb(f"[长江雨课堂] ({idx}/{len(courses)}) 正在扫描：{cname}")
        course_activities: list[dict[str, Any]] = []
        for page_no in range(10):
            api_path = f"/v2/api/web/logs/learn/{cid}?actype=-1&page={page_no}&offset=20&sort=-1"
            payload = _fetch_json_in_page(page, api_path, classroom_id=cid)
            if not payload:
                break
            batch = _extract_activities_from_payload(payload)
            if not batch:
                break
            course_activities.extend(batch)
            if len(debug_snapshot["sample_activities"]) < 8:
                debug_snapshot["sample_activities"].extend(batch[:3])
            if len(batch) < 20:
                break
            time.sleep(0.25)

        parsed = parse_yuketang_activities(
            course_activities,
            course,
            base_url=base_url,
            include_exams=include_exams,
            include_video_tasks=include_video_tasks,
            include_overdue=include_overdue,
        )
        all_items.extend(parsed)
        time.sleep(0.25)

    # DOM fallback if API returned zero homework items while courses exist
    if courses and not all_items:
        log_cb("[长江雨课堂] API 未直接返回待办作业，正在尝试通过课程页面兜底读取...")
        debug_snapshot["dom_fallback_used"] = True
        for course in courses:
            cid = course["classroom_id"]
            cname = course["course_name"]
            captured: list[dict[str, Any]] = []

            def _on_resp(resp: Any) -> None:
                try:
                    if cid in (resp.url or "") and "json" in (resp.headers.get("content-type") or "").lower():
                        data = resp.json()
                        if isinstance(data, dict):
                            captured.append(data)
                except Exception:
                    pass

            page.on("response", _on_resp)
            try:
                page.goto(f"{base_url}/v2/web/studentLog/{cid}", wait_until="domcontentloaded", timeout=30000)
                time.sleep(2.5)
                # Try clicking homework/quiz tab if visible
                for label in ("作业", "测验", "考试"):
                    try:
                        tab = page.get_by_text(label, exact=True).first
                        if tab.is_visible(timeout=500):
                            tab.click(timeout=1500)
                            time.sleep(1.2)
                    except Exception:
                        pass
                for cap in captured:
                    acts = _extract_activities_from_payload(cap)
                    if acts:
                        all_items.extend(
                            parse_yuketang_activities(
                                acts,
                                course,
                                base_url=base_url,
                                include_exams=include_exams,
                                include_video_tasks=include_video_tasks,
                                include_overdue=include_overdue,
                            )
                        )
                dom_rows = _extract_dom_rows(page)
                all_items.extend(
                    parse_yuketang_dom_rows(
                        dom_rows,
                        course,
                        base_url=base_url,
                        include_exams=include_exams,
                        include_overdue=include_overdue,
                    )
                )
            except Exception as exc:
                warnings.append(f"{cname} 页面兜底读取失败：{exc}")
            finally:
                try:
                    page.remove_listener("response", _on_resp)
                except Exception:
                    pass

    # Deduplicate by id
    deduped: dict[str, HomeworkItem] = {}
    for item in all_items:
        prev = deduped.get(item.id)
        if prev is None or (prev.deadline_ts is None and item.deadline_ts is not None):
            deduped[item.id] = item
    final_items = list(deduped.values())

    debug_file = storage.save_debug_snapshot("yuketang_raw", debug_snapshot)
    msg = f"同步完成：扫描 {len(courses)} 门课程，发现 {len(final_items)} 项未完成任务。"
    log_cb(f"[长江雨课堂] {msg}")
    return SyncResult(
        platform="yuketang",
        ok=True,
        message=msg,
        courses_count=len(courses),
        items=final_items,
        warnings=warnings,
        debug_file=debug_file,
    )
