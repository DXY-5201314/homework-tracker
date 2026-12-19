from __future__ import annotations

import json
import threading
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

from homework_tracker.collectors.yuketang import (
    parse_yuketang_activities,
    parse_yuketang_courses,
    parse_yuketang_dom_rows,
)
from homework_tracker.collectors.zhihuishu import (
    deduplicate_items,
    extract_zhihuishu_courses_from_json,
    extract_zhihuishu_homework_from_dom_blocks,
    extract_zhihuishu_homework_from_json,
)
from homework_tracker.models import (
    LOCAL_TZ,
    HomeworkItem,
    SyncResult,
    compute_urgency,
    parse_deadline,
    render_csv,
    render_markdown,
    sort_items,
)
from homework_tracker.server import create_server
from homework_tracker.storage import AppStorage, sanitize_debug_payload

NOW_DT = datetime(2026, 12, 19, 23, 0, 0, tzinfo=LOCAL_TZ)
NOW_TS = int(NOW_DT.timestamp())


def test_parse_deadline_variants():
    # Epoch seconds & milliseconds
    ts_sec, text_sec = parse_deadline(NOW_TS + 3600, now=NOW_DT)
    assert ts_sec == NOW_TS + 3600
    assert text_sec == "2026-12-20 00:00"

    ts_ms, text_ms = parse_deadline((NOW_TS + 7200) * 1000, now=NOW_DT)
    assert ts_ms == NOW_TS + 7200
    assert text_ms == "2026-12-20 01:00"

    # Embedded Chinese date & range (picks END time)
    ts_range, text_range = parse_deadline("2026-12-01 08:00 至 2026-12-25 23:59", now=NOW_DT)
    assert ts_range == int(datetime(2026, 12, 25, 23, 59, tzinfo=LOCAL_TZ).timestamp())
    assert text_range == "2026-12-25 23:59"

    ts_cn, text_cn = parse_deadline("截止时间：2026年12月21日 18:30", now=NOW_DT)
    assert ts_cn == int(datetime(2026, 12, 21, 18, 30, tzinfo=LOCAL_TZ).timestamp())
    assert text_cn == "2026-12-21 18:30"

    # Month-day wraps to next year when far in the past
    ts_wrap, text_wrap = parse_deadline("1月10日 20:00", now=NOW_DT)
    assert text_wrap == "2027-01-10 20:00"
    assert ts_wrap is not None

    # Empty / unlimited
    assert parse_deadline(None, now=NOW_DT) == (None, "无明确截止时间")
    assert parse_deadline("不限", now=NOW_DT) == (None, "无明确截止时间")


def test_compute_urgency_and_sort():
    assert compute_urgency(NOW_TS - 3700, NOW_TS)[0] == "overdue"
    assert compute_urgency(NOW_TS + 3600, NOW_TS)[0] == "urgent_24h"
    assert compute_urgency(NOW_TS + 2 * 86400, NOW_TS)[0] == "soon_3d"
    assert compute_urgency(NOW_TS + 5 * 86400, NOW_TS)[0] == "normal"
    assert compute_urgency(None, NOW_TS)[0] == "no_deadline"

    items = [
        HomeworkItem("a", "zhihuishu", "智慧树", "高数", "1", "无截止作业", "作业", "未完成", None, "无明确截止时间", ""),
        HomeworkItem("b", "yuketang", "长江雨课堂", "线代", "2", "下周作业", "作业", "未完成", NOW_TS + 7 * 86400, "2026-12-26 23:00", ""),
        HomeworkItem("c", "yuketang", "长江雨课堂", "英语", "3", "明早截止", "测验", "未提交", NOW_TS + 3600, "2026-12-20 00:00", ""),
    ]
    sorted_ids = [i.id for i in sort_items(items, NOW_TS)]
    assert sorted_ids == ["c", "b", "a"]


def test_yuketang_parsers():
    course_payload = {
        "errcode": 0,
        "data": {
            "list": [
                {"classroom_id": 101, "course": {"name": "数据结构"}, "teacher": {"name": "张老师"}, "is_archive": False},
                {"classroom_id": 102, "course": {"name": "归档课"}, "is_archive": True},
            ]
        },
    }
    courses = parse_yuketang_courses(course_payload)
    assert len(courses) == 1
    assert courses[0]["classroom_id"] == "101"
    assert courses[0]["course_name"] == "数据结构"

    acts = [
        {"type": 15, "title": "停课公告"},
        {"type": 17, "title": "第1章视频", "is_finished": False},
        {"type": 19, "title": "第1次作业", "is_finished": True, "deadline": (NOW_TS + 86400) * 1000},
        {"type": 19, "title": "第2次作业", "is_finished": False, "deadline": (NOW_TS + 86400) * 1000, "courseware_id": 999},
        {"type": 6, "title": "期中考试", "status_text": "未提交", "deadline": (NOW_TS - 3600) * 1000},
    ]
    items = parse_yuketang_activities(
        acts, courses[0], "https://changjiang.yuketang.cn", include_exams=True, include_video_tasks=False, include_overdue=True, now_ts=NOW_TS
    )
    assert [i.title for i in items] == ["第2次作业", "期中考试"]
    assert items[0].category == "作业"
    assert items[1].category == "考试"

    # Without overdue and exams
    items_filtered = parse_yuketang_activities(
        acts, courses[0], "https://changjiang.yuketang.cn", include_exams=False, include_overdue=False, now_ts=NOW_TS
    )
    assert [i.title for i in items_filtered] == ["第2次作业"]

    # DOM fallback
    dom_rows = [
        {"text": "第三次书面作业\n未提交\n截止时间：2026-12-22 23:59", "href": "/v2/web/studentLog/101"},
        {"text": "第一次作业\n已完成\n得分：98", "href": "/v2/web/studentLog/101"},
    ]
    dom_items = parse_yuketang_dom_rows(dom_rows, courses[0], "https://changjiang.yuketang.cn", now_ts=NOW_TS)
    assert len(dom_items) == 1
    assert dom_items[0].title == "第三次书面作业"
    assert dom_items[0].deadline_text == "2026-12-22 23:59"


def test_zhihuishu_parsers_and_dedup():
    captured_courses = [
        {
            "url": "https://onlineservice-api.zhihuishu.com/gateway/t/v1/student/course/share/queryShareCourseInfo",
            "data": {
                "result": {
                    "courseOpenDtos": [
                        {"courseId": 555, "recruitId": 666, "courseName": "计算机网络", "progress": "30%"}
                    ]
                }
            },
        }
    ]
    courses = extract_zhihuishu_courses_from_json(captured_courses)
    assert len(courses) == 1
    assert courses[0]["course_name"] == "计算机网络"

    captured_hw = [
        {
            "url": "https://studyservice-api.zhihuishu.com/api/homework/unsubmitList",
            "data": {
                "data": [
                    {"homeworkId": 1, "homeworkName": "第一章课后作业", "endTime": "2026-12-24 23:59:00", "isSubmit": 0},
                    {"homeworkId": 2, "homeworkName": "已交作业", "endTime": "2026-12-20 23:59:00", "isSubmit": 1},
                ]
            },
        }
    ]
    json_items = extract_zhihuishu_homework_from_json(
        captured_hw, "计算机网络", "555", "https://onlineweb.zhihuishu.com/onlinestuh5", now_ts=NOW_TS
    )
    assert len(json_items) == 1
    assert json_items[0].title == "第一章课后作业"
    assert json_items[0].deadline_text == "2026-12-24 23:59"

    dom_blocks = [
        {"text": "第一章课后作业\n未提交\n截止时间：2026-12-24 23:59", "href": ""},
        {"text": "第二章章测试\n去完成\n2026-12-21 12:00 截止", "href": "https://examh5.zhihuishu.com/test/2"},
        {"text": "导论测试\n已完成\n查看成绩", "href": ""},
    ]
    dom_items = extract_zhihuishu_homework_from_dom_blocks(
        dom_blocks, "计算机网络", "555", "https://onlineweb.zhihuishu.com/onlinestuh5", now_ts=NOW_TS
    )
    assert len(dom_items) == 2

    merged = deduplicate_items(json_items + dom_items)
    assert len(merged) == 2
    by_title = {i.title: i for i in merged}
    assert by_title["第一章课后作业"].extra["source"] == "json"
    assert by_title["第二章章测试"].category == "测验"


def test_storage_export_and_sanitization(tmp_path: Path):
    storage = AppStorage(tmp_path)
    yk_item = HomeworkItem("yk1", "yuketang", "长江雨课堂", "高数", "1", "作业一", "作业", "未完成", NOW_TS + 3600, "2026-12-20 00:00", "https://changjiang.yuketang.cn/v2/web/studentLog/1")
    zhs_item = HomeworkItem("zhs1", "zhihuishu", "智慧树", "毛概", "2", "章测试二", "测验", "未提交", NOW_TS + 2 * 86400, "2026-12-21 23:00", "https://onlineweb.zhihuishu.com/onlinestuh5")

    storage.save_platform_result(SyncResult("yuketang", True, "ok", 1, [yk_item]))
    storage.save_platform_result(SyncResult("zhihuishu", True, "ok", 1, [zhs_item]))
    assert len(storage.load_items()) == 2

    # Updating one platform keeps the other intact
    storage.save_platform_result(SyncResult("yuketang", True, "ok", 1, []))
    assert [i.id for i in storage.load_items()] == ["zhs1"]

    md = render_markdown([yk_item, zhs_item], done_ids={"yk1"}, include_done=False, now_ts=NOW_TS)
    assert "章测试二" in md
    assert "作业一" not in md

    csv_text = render_csv([yk_item, zhs_item], done_ids={"yk1"}, now_ts=NOW_TS)
    assert csv_text.startswith("\ufeff")
    assert "作业一" in csv_text and "是" in csv_text

    # Debug sanitizer strips sensitive fields
    cleaned = sanitize_debug_payload({"cookie": "abc", "token": "xyz", "safe": {"sessionId": "123", "title": "作业"}})
    assert cleaned["cookie"] == "<redacted>"
    assert cleaned["token"] == "<redacted>"
    assert cleaned["safe"]["sessionId"] == "<redacted>"
    assert cleaned["safe"]["title"] == "作业"


def test_http_server_smoke(tmp_path: Path):
    storage = AppStorage(tmp_path)
    item = HomeworkItem("id1", "yuketang", "长江雨课堂", "算法", "10", "实验一", "作业", "未提交", NOW_TS + 5000, "2026-12-20 00:23", "https://changjiang.yuketang.cn")
    storage.save_platform_result(SyncResult("yuketang", True, "ok", 1, [item]))

    server = create_server(storage, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/") as r:
            assert r.status == 200
            html = r.read().decode("utf-8")
            assert "未完成作业汇总看板" in html

        with urllib.request.urlopen(f"{base}/api/state") as r:
            data = json.loads(r.read().decode("utf-8"))
            assert data["stats"]["total"] == 1
            assert data["items"][0]["id"] == "id1"

        req = urllib.request.Request(
            f"{base}/api/done",
            data=json.dumps({"id": "id1", "done": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as r:
            assert json.loads(r.read().decode("utf-8"))["done_ids"] == ["id1"]

        req_cfg = urllib.request.Request(
            f"{base}/api/config",
            data=json.dumps({"include_exams": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_cfg) as r:
            assert json.loads(r.read().decode("utf-8"))["config"]["include_exams"] is False

        with urllib.request.urlopen(f"{base}/api/export?format=csv&include_done=1") as r:
            csv_body = r.read().decode("utf-8")
            assert "实验一" in csv_body

        req_stop = urllib.request.Request(
            f"{base}/api/shutdown",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_stop) as r:
            assert json.loads(r.read().decode("utf-8"))["ok"] is True
        thread.join(timeout=3.0)
        assert not thread.is_alive()
    finally:
        server.server_close()
