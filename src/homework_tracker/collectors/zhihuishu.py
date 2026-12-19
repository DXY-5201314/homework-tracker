from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any, Callable

from playwright.sync_api import BrowserContext, Page

from ..browser import get_primary_page, wait_for_zhihuishu_login
from ..models import LOCAL_TZ, HomeworkItem, SyncResult, make_item_id, parse_deadline
from ..storage import AppStorage

LogFn = Callable[[str], None]

_HW_URL_KEYWORDS = (
    "exam",
    "homework",
    "quiz",
    "test",
    "task",
    "paper",
    "assignment",
    "unsubmit",
    "chapter",
    "work",
)
_DONE_WORDS = re.compile(r"已完成|已提交|已批改|已批阅|已交卷|查看成绩|查看详情|已截止且已交|submitted|finished|completed|graded", re.IGNORECASE)
_UNDONE_WORDS = re.compile(r"未提交|未完成|待完成|未作答|去完成|开始答题|进入考试|继续答题|未开始|进行中|待提交|补交|unsubmit|unfinished|pending|todo", re.IGNORECASE)
_EXAM_WORDS = re.compile(r"考试|期中|期末|试卷|exam", re.IGNORECASE)
_QUIZ_WORDS = re.compile(r"测验|测试|随堂|章节测试|章测试|quiz|test", re.IGNORECASE)

_TITLE_KEYS = (
    "examName",
    "homeworkName",
    "paperName",
    "taskName",
    "assignmentName",
    "quizName",
    "testName",
    "title",
    "name",
)
_DEADLINE_KEYS = (
    "submitEndTime",
    "endTime",
    "deadline",
    "expireTime",
    "examEndTime",
    "finishEndTime",
    "limitTime",
    "endDate",
)
_STATUS_KEYS = (
    "submitStatus",
    "examStatus",
    "answerStatus",
    "homeworkStatus",
    "isSubmit",
    "isSubmitted",
    "isFinished",
    "isComplete",
    "statusName",
    "stateName",
    "status",
    "state",
)
_ID_KEYS = ("examId", "homeworkId", "paperId", "taskId", "assignmentId", "quizId", "id")


def _walk_dicts(obj: Any, _depth: int = 0) -> list[dict[str, Any]]:
    if _depth > 7:
        return []
    out: list[dict[str, Any]] = []
    if isinstance(obj, dict):
        out.append(obj)
        for v in obj.values():
            out.extend(_walk_dicts(v, _depth + 1))
    elif isinstance(obj, list):
        for item in obj[:200]:
            out.extend(_walk_dicts(item, _depth + 1))
    return out


def extract_zhihuishu_courses_from_json(captured_responses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    courses: list[dict[str, Any]] = []
    seen: set[str] = set()
    for resp in captured_responses:
        url = str(resp.get("url") or "").lower()
        if not any(k in url for k in ("course", "share", "recruit", "campus", "flip")):
            continue
        payload = resp.get("data")
        for node in _walk_dicts(payload):
            cname = node.get("courseName") or node.get("recruitName") or node.get("name")
            cid = node.get("courseId") or node.get("recruitId")
            if not cname or not cid:
                continue
            cname_s = str(cname).strip()
            cid_s = str(cid).strip()
            if len(cname_s) < 2 or len(cname_s) > 80:
                continue
            # Filter out chapter/lesson objects that lack course-level identifiers
            if not any(k in node for k in ("secret", "recruitId", "teacherName", "courseImg", "progress", "courseType")):
                continue
            key = f"{cid_s}|{cname_s}"
            if key in seen:
                continue
            seen.add(key)
            ctype = "翻转课" if ("flip" in url or "campus" in url or "校内" in str(node.get("courseType") or "")) else "共享课"
            courses.append(
                {
                    "course_id": cid_s,
                    "recruit_id": str(node.get("recruitId") or ""),
                    "course_name": cname_s,
                    "course_type": ctype,
                    "url": str(node.get("courseUrl") or node.get("url") or ""),
                }
            )
    return courses


def _classify_category(title: str, url_hint: str = "") -> str:
    combined = f"{title} {url_hint}"
    if _EXAM_WORDS.search(combined):
        return "考试"
    if _QUIZ_WORDS.search(combined):
        return "测验"
    return "作业"


def _evaluate_zhs_status(node: dict[str, Any], url_hint: str) -> tuple[bool | None, str]:
    """Return (is_done, status_label). None means ambiguous."""
    url_is_unsubmit = "unsubmit" in url_hint.lower() or "undo" in url_hint.lower()

    for key in ("isSubmit", "isSubmitted", "isFinished", "isComplete"):
        if key in node and node[key] is not None:
            val = node[key]
            if isinstance(val, bool):
                return (True, "已提交") if val else (False, "未提交")
            if isinstance(val, (int, float)):
                return (True, "已提交") if int(val) == 1 else (False, "未提交")
            if isinstance(val, str):
                s = val.strip().lower()
                if s in {"1", "true", "yes", "submitted", "finished"}:
                    return True, "已提交"
                if s in {"0", "false", "no", "unsubmit", "unfinished"}:
                    return False, "未提交"

    for key in ("statusName", "stateName", "submitStatusName", "examStatusName"):
        val = node.get(key)
        if isinstance(val, str) and val.strip():
            txt = val.strip()
            if _DONE_WORDS.search(txt) and not _UNDONE_WORDS.search(txt):
                return True, txt
            if _UNDONE_WORDS.search(txt):
                return False, txt

    for key in ("submitStatus", "examStatus", "answerStatus", "homeworkStatus", "status", "state"):
        val = node.get(key)
        if isinstance(val, str) and val.strip():
            txt = val.strip()
            if _DONE_WORDS.search(txt):
                return True, txt
            if _UNDONE_WORDS.search(txt):
                return False, txt
        elif isinstance(val, (int, float)):
            iv = int(val)
            if url_is_unsubmit:
                return False, "未提交"
            if key in {"submitStatus", "answerStatus"}:
                if iv in {0, 1}:
                    return (False, "未提交") if iv == 0 else (True, "已提交")

    if url_is_unsubmit:
        return False, "未提交"
    return None, "未完成"


def extract_zhihuishu_homework_from_json(
    captured_responses: list[dict[str, Any]],
    course_name: str,
    course_id: str,
    fallback_url: str,
    include_exams: bool = True,
    include_overdue: bool = True,
    now_ts: int | None = None,
) -> list[HomeworkItem]:
    if now_ts is None:
        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
    items: list[HomeworkItem] = []

    for resp in captured_responses:
        url = str(resp.get("url") or "")
        url_l = url.lower()
        if not any(k in url_l for k in _HW_URL_KEYWORDS):
            continue
        payload = resp.get("data")
        for node in _walk_dicts(payload):
            title = ""
            for tk in _TITLE_KEYS:
                val = node.get(tk)
                if isinstance(val, str) and 2 <= len(val.strip()) <= 120:
                    title = val.strip()
                    break
            if not title:
                continue

            has_task_meta = any(k in node for k in (*_DEADLINE_KEYS, *_STATUS_KEYS))
            if not has_task_meta:
                continue

            is_done, status_label = _evaluate_zhs_status(node, url_l)
            if is_done is True:
                continue
            if is_done is None and not ("unsubmit" in url_l or "作业" in title or "测验" in title or "考试" in title or "测试" in title):
                continue

            category = _classify_category(title, url_l)
            if category == "考试" and not include_exams:
                continue

            deadline_raw = None
            for dk in _DEADLINE_KEYS:
                val = node.get(dk)
                if val not in (None, "", 0, "0"):
                    deadline_raw = val
                    break
            deadline_ts, deadline_text = parse_deadline(deadline_raw, now=now_ts)
            if not include_overdue and deadline_ts is not None and deadline_ts < now_ts:
                continue

            raw_id = ""
            for ik in _ID_KEYS:
                val = node.get(ik)
                if val not in (None, ""):
                    raw_id = str(val)
                    break

            item_url = fallback_url
            for uk in ("url", "jumpUrl", "examUrl", "link"):
                uv = node.get(uk)
                if isinstance(uv, str) and uv.startswith("http"):
                    item_url = uv
                    break

            items.append(
                HomeworkItem(
                    id=make_item_id("zhihuishu", course_id, raw_id, title),
                    platform="zhihuishu",
                    platform_label="智慧树",
                    course_name=course_name,
                    course_id=course_id,
                    title=title,
                    category=category,
                    status=status_label,
                    deadline_ts=deadline_ts,
                    deadline_text=deadline_text,
                    url=item_url,
                    extra={"source": "json", "api_url": url[:160]},
                )
            )
    return items


def extract_zhihuishu_homework_from_dom_blocks(
    blocks: list[dict[str, Any]],
    course_name: str,
    course_id: str,
    fallback_url: str,
    include_exams: bool = True,
    include_overdue: bool = True,
    now_ts: int | None = None,
) -> list[HomeworkItem]:
    if now_ts is None:
        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
    items: list[HomeworkItem] = []

    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        text = str(blk.get("text") or "").strip()
        if len(text) < 4:
            continue
        has_done = bool(_DONE_WORDS.search(text))
        has_undone = bool(_UNDONE_WORDS.search(text))
        if has_done and not has_undone:
            continue
        if not has_undone:
            continue

        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if not lines:
            continue
        # Pick the most title-like first line (skip pure status chips)
        title = ""
        for ln in lines:
            if len(ln) <= 3 and _UNDONE_WORDS.search(ln):
                continue
            if ln in {"未提交", "未完成", "待完成", "未开始", "进行中", "作业", "考试", "测验", "去完成", "开始答题"}:
                continue
            if re.match(r"^(截止|时间|开始时间|结束时间|得分|成绩)[:：]", ln):
                continue
            title = ln[:100]
            break
        if not title:
            title = lines[0][:100]

        category = _classify_category(f"{title} {text}")
        if category == "考试" and not include_exams:
            continue

        deadline_ts, deadline_text = parse_deadline(text, now=now_ts)
        if not include_overdue and deadline_ts is not None and deadline_ts < now_ts:
            continue

        m = _UNDONE_WORDS.search(text)
        status = m.group(0) if m else "未完成"
        href = str(blk.get("href") or "")
        url = href if href.startswith("http") else fallback_url

        items.append(
            HomeworkItem(
                id=make_item_id("zhihuishu", course_id, "dom", title),
                platform="zhihuishu",
                platform_label="智慧树",
                course_name=course_name,
                course_id=course_id,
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


def deduplicate_items(items: list[HomeworkItem]) -> list[HomeworkItem]:
    merged: dict[str, HomeworkItem] = {}
    for item in items:
        norm_title = re.sub(r"\s+", "", item.title).lower()
        key = f"{item.platform}|{item.course_id or item.course_name}|{norm_title}"
        prev = merged.get(key)
        if prev is None:
            merged[key] = item
            continue
        # Prefer item with parsed deadline and JSON source / richer URL
        prev_score = (
            1 if prev.deadline_ts is not None else 0,
            1 if prev.extra.get("source") == "json" else 0,
            len(prev.url),
        )
        cur_score = (
            1 if item.deadline_ts is not None else 0,
            1 if item.extra.get("source") == "json" else 0,
            len(item.url),
        )
        if cur_score > prev_score:
            merged[key] = item
    return list(merged.values())


def _extract_course_cards_dom(page: Page) -> list[dict[str, str]]:
    try:
        cards = page.evaluate(
            """() => {
                const selectors = [
                    '.course-item',
                    '.share-course-item',
                    '.courseList-item',
                    '.courses-list li',
                    '.course-card',
                    '[class*="course-item"]',
                    '[class*="courseCard"]'
                ];
                const seen = new Set();
                const out = [];
                for (const sel of selectors) {
                    const els = document.querySelectorAll(sel);
                    for (let i = 0; i < els.length; i++) {
                        const el = els[i];
                        const text = (el.innerText || '').trim();
                        if (text.length < 2 || text.length > 300) continue;
                        const lines = text.split(/\\n+/).map(s => s.trim()).filter(Boolean);
                        if (!lines.length) continue;
                        const title = lines.find(l => l.length >= 2 && l.length <= 60 && !/^(进度|学分|进入学习|作业考试|已完成|进行中)/.test(l)) || lines[0];
                        if (seen.has(title)) continue;
                        seen.add(title);
                        const a = el.querySelector('a[href]');
                        out.push({ course_name: title, selector: sel, index: String(i), href: a ? (a.href || '') : '' });
                    }
                    if (out.length > 0) break;
                }
                return out;
            }"""
        )
        return cards if isinstance(cards, list) else []
    except Exception:
        return []


def _extract_hw_dom_blocks(page: Page) -> list[dict[str, str]]:
    try:
        blocks = page.evaluate(
            """() => {
                const selectors = [
                    '.homework-item',
                    '.exam-item',
                    '.task-item',
                    '.el-table__row',
                    '.list-item',
                    'tr',
                    '[class*="homework"]',
                    '[class*="exam-card"]',
                    '[class*="task"]'
                ];
                const seen = new Set();
                const out = [];
                for (const sel of selectors) {
                    const els = document.querySelectorAll(sel);
                    for (const el of els) {
                        const text = (el.innerText || '').trim();
                        if (text.length < 6 || text.length > 450) continue;
                        if (!/(未提交|未完成|待完成|未作答|去完成|开始答题|进入考试|继续答题|未开始|进行中|已完成|已提交)/.test(text)) continue;
                        if (seen.has(text)) continue;
                        seen.add(text);
                        const a = el.querySelector('a[href]');
                        out.push({ text, href: a ? (a.href || '') : '' });
                    }
                    if (out.length >= 40) break;
                }
                return out.slice(0, 120);
            }"""
        )
        return blocks if isinstance(blocks, list) else []
    except Exception:
        return []


def _attach_json_capture(page: Page, bucket: list[dict[str, Any]]) -> Callable[[Any], None]:
    def _on_response(resp: Any) -> None:
        try:
            url = str(resp.url or "")
            if "zhihuishu.com" not in url.lower():
                return
            ctype = str(resp.headers.get("content-type") or "").lower()
            if "json" not in ctype and "text/plain" not in ctype:
                return
            data = resp.json()
            if isinstance(data, (dict, list)):
                bucket.append({"url": url, "data": data})
        except Exception:
            pass

    page.on("response", _on_response)
    return _on_response


def collect_zhihuishu(
    context: BrowserContext,
    config: dict[str, Any],
    storage: AppStorage,
    log_cb: LogFn,
) -> SyncResult:
    home_url = str(config.get("zhihuishu_home_url") or "https://onlineweb.zhihuishu.com/onlinestuh5")
    timeout = int(config.get("login_timeout_seconds") or 240)
    include_exams = bool(config.get("include_exams", True))
    include_overdue = bool(config.get("include_overdue", True))
    warnings: list[str] = []

    home_captures: list[dict[str, Any]] = []
    page = get_primary_page(context)
    home_listener = _attach_json_capture(page, home_captures)

    try:
        log_cb(f"[智慧树] 正在打开 {home_url} ...")
        page.goto(home_url, wait_until="domcontentloaded", timeout=45000)
        time.sleep(2.5)
    except Exception as exc:
        try:
            page.remove_listener("response", home_listener)
        except Exception:
            pass
        return SyncResult(
            platform="zhihuishu",
            ok=False,
            message=f"打开智慧树失败：{exc}",
            warnings=[str(exc)],
        )

    if not wait_for_zhihuishu_login(page, timeout, log_cb):
        try:
            page.remove_listener("response", home_listener)
        except Exception:
            pass
        return SyncResult(
            platform="zhihuishu",
            ok=False,
            message="智慧树未完成登录，已跳过同步。",
        )

    # Wait for course list requests & cards to settle
    time.sleep(3.5)

    # Switch between 「共享课」 and 「翻转课/校内课」 tabs if present
    tab_names_seen: list[str] = []
    for tab_label in ("共享课", "翻转课", "校内课"):
        try:
            tab = page.get_by_text(tab_label, exact=False).first
            if tab.is_visible(timeout=600):
                tab.click(timeout=1500)
                tab_names_seen.append(tab_label)
                time.sleep(2.0)
        except Exception:
            pass

    # Return to default tab if we clicked others
    if tab_names_seen:
        try:
            first_tab = page.get_by_text(tab_names_seen[0], exact=False).first
            if first_tab.is_visible(timeout=500):
                first_tab.click(timeout=1500)
                time.sleep(1.5)
        except Exception:
            pass

    json_courses = extract_zhihuishu_courses_from_json(home_captures)
    dom_cards = _extract_course_cards_dom(page)
    courses_count = max(len(json_courses), len(dom_cards))
    log_cb(f"[智慧树] 识别到课程卡片 {len(dom_cards)} 张，接口课程 {len(json_courses)} 门。")

    all_items: list[HomeworkItem] = []
    debug_info: dict[str, Any] = {
        "home_url": home_url,
        "final_url": page.url,
        "captured_home_urls": [c["url"] for c in home_captures[:40]],
        "json_courses_count": len(json_courses),
        "dom_cards_count": len(dom_cards),
        "course_scans": [],
    }

    # Try scanning homework/exam page for each visible course card
    for idx, card in enumerate(dom_cards[:25], start=1):
        cname = card["course_name"]
        cid = ""
        for jc in json_courses:
            if jc["course_name"] in cname or cname in jc["course_name"]:
                cid = jc["course_id"]
                break
        log_cb(f"[智慧树] ({idx}/{len(dom_cards)}) 正在扫描：{cname}")

        course_captures: list[dict[str, Any]] = []
        target_page: Page | None = None
        spawned_new_tab = False
        temp_listener: Callable[[Any], None] | None = None

        try:
            # Always re-locate the card element on home page
            el = page.locator(card["selector"]).nth(int(card["index"]))
            if not el.is_visible(timeout=1500):
                continue

            # Prefer clicking a direct 「作业考试」/「作业」/「考试」 link on the card
            clicked = False
            for btn_label in ("作业考试", "作业", "考试"):
                try:
                    btn = el.get_by_text(btn_label, exact=False).first
                    if btn.is_visible(timeout=400):
                        try:
                            with context.expect_page(timeout=3500) as new_page_info:
                                btn.click(timeout=2000)
                            target_page = new_page_info.value
                            spawned_new_tab = True
                        except Exception:
                            target_page = page
                        clicked = True
                        break
                except Exception:
                    pass

            if not clicked:
                # Click card itself to enter course, then look for 「作业考试」 tab
                try:
                    with context.expect_page(timeout=3500) as new_page_info:
                        el.click(timeout=2000)
                    target_page = new_page_info.value
                    spawned_new_tab = True
                except Exception:
                    target_page = page

            if target_page is None:
                continue

            temp_listener = _attach_json_capture(target_page, course_captures)
            try:
                target_page.wait_for_load_state("domcontentloaded", timeout=15000)
            except Exception:
                pass
            time.sleep(2.5)

            # If we landed on course home, try clicking sidebar 「作业考试」
            if not clicked:
                for nav_label in ("作业考试", "章测试", "课程作业", "考试"):
                    try:
                        nav = target_page.get_by_text(nav_label, exact=False).first
                        if nav.is_visible(timeout=600):
                            nav.click(timeout=2000)
                            time.sleep(2.2)
                            break
                    except Exception:
                        pass

            # Try switching to unfinished sub-tab if present
            for sub_label in ("未完成", "未提交", "待完成", "未上交"):
                try:
                    sub = target_page.get_by_text(sub_label, exact=True).first
                    if sub.is_visible(timeout=400):
                        sub.click(timeout=1500)
                        time.sleep(1.5)
                        break
                except Exception:
                    pass

            fallback_url = target_page.url or card.get("href") or home_url
            json_items = extract_zhihuishu_homework_from_json(
                course_captures,
                course_name=cname,
                course_id=cid or cname,
                fallback_url=fallback_url,
                include_exams=include_exams,
                include_overdue=include_overdue,
            )
            dom_blocks = _extract_hw_dom_blocks(target_page)
            dom_items = extract_zhihuishu_homework_from_dom_blocks(
                dom_blocks,
                course_name=cname,
                course_id=cid or cname,
                fallback_url=fallback_url,
                include_exams=include_exams,
                include_overdue=include_overdue,
            )
            merged_course = deduplicate_items(json_items + dom_items)
            all_items.extend(merged_course)
            debug_info["course_scans"].append(
                {
                    "course_name": cname,
                    "target_url": fallback_url,
                    "captured_urls": [c["url"] for c in course_captures[:25]],
                    "dom_blocks_count": len(dom_blocks),
                    "json_items_count": len(json_items),
                    "dom_items_count": len(dom_items),
                }
            )
        except Exception as exc:
            warnings.append(f"智慧树课程「{cname}」扫描出错：{exc}")
        finally:
            if target_page is not None and temp_listener is not None:
                try:
                    target_page.remove_listener("response", temp_listener)
                except Exception:
                    pass
            if spawned_new_tab and target_page is not None:
                try:
                    target_page.close()
                except Exception:
                    pass
            elif target_page is page and page.url != home_url:
                try:
                    page.goto(home_url, wait_until="domcontentloaded", timeout=20000)
                    time.sleep(2.0)
                except Exception:
                    pass
            time.sleep(0.4)

    # Also check any homework payloads captured directly on home page
    all_items.extend(
        extract_zhihuishu_homework_from_json(
            home_captures,
            course_name="智慧树综合待办",
            course_id="home",
            fallback_url=home_url,
            include_exams=include_exams,
            include_overdue=include_overdue,
        )
    )

    try:
        page.remove_listener("response", home_listener)
    except Exception:
        pass

    final_items = deduplicate_items(all_items)
    debug_file = storage.save_debug_snapshot("zhihuishu_raw", debug_info)

    if courses_count == 0:
        warnings.append("未能识别到智慧树课程卡片，请确认已进入学生端课程主页；诊断日志已保存至 data/debug/zhihuishu_raw.json。")
    elif not final_items:
        warnings.append("未在智慧树页面检测到未完成作业。若实际仍有作业，可能是学校定制页面接口/DOM 不同，可将 data/debug/zhihuishu_raw.json 发给我微调。")

    msg = f"同步完成：扫描 {courses_count} 门课程，发现 {len(final_items)} 项未完成任务。"
    log_cb(f"[智慧树] {msg}")
    return SyncResult(
        platform="zhihuishu",
        ok=True,
        message=msg,
        courses_count=courses_count,
        items=final_items,
        warnings=warnings,
        debug_file=debug_file,
    )
