"""展览排期迁移与作品借出测试。

覆盖需求里点名的场景：
* 存量展期字符串迁移成可核验日期版本，原文字留存可回查；
* 歧义展期只保留原文、等待修订，不默认成可签出档期；
* 旧格式 E1 等待确认、再提交重叠 E2、重启后用原编号继续；
* 同一作品不得从接续版本得到两笔覆盖相同日期的借出；
* 作品收录里实际登记借出/还件，并按有效展期核对后再交接。
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.periods import parse_period_text
from app.seed import SEED_ROWS
from app.store import store

client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_path = f"{tmpdir}/periods_workbench.sqlite3"
    monkeypatch.setenv("WORKBENCH_DB", db_path)
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(p))
    db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
    db.executemany(
        "INSERT OR IGNORE INTO modules VALUES (?,?)",
        [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
    )
    db.commit()
    db.close()
    store.path = p
    store.active.set(None)
    store.__init__()
    yield


def post(url: str, body: dict) -> dict:
    resp = client.post(url, json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def create_exhibition(name: str, period: str, artifact_id: int) -> dict:
    result = post("/api/exhibition", {"values": {
        "展览名称": name, "展期起止": period, "参展作品": "占位", "artifact_id": artifact_id,
    }})
    assert result["ok"] is True, result["message"]
    return result["entry"]


# ==================== 迁移 ====================


def test_migration_keeps_original_text_and_adds_verifiable_dates():
    row = store.find("exhibition", 1)
    assert row["展期起止原文"] == "2024-06-01至2024-08-31"
    assert row["迁移前展期起止"] == "2024-06-01至2024-08-31"
    assert row["展期开始"] == "2024-06-01"
    assert row["展期结束"] == "2024-08-31"
    assert row["展期核对状态"] == "已核对"
    assert row["可排期"] is True

    periods = client.get("/api/exhibition/1/periods").json()["periods"]
    assert len(periods) == 1
    assert periods[0]["original_text"] == "2024-06-01至2024-08-31"
    assert periods[0]["start_date"] == "2024-06-01"
    assert periods[0]["state"] == "confirmed"
    assert periods[0]["legacy"] == 1


def test_migration_keeps_previously_submitted_legacy_record_confirmable():
    # 切换前已提交、等待确认的旧展项：迁移后仍有待确认版本，可继续确认。
    with store.edit("exhibition"):
        record = store.find("exhibition", 4)
        record["status"] = "待确认"
        record["pending"] = True
    store.__init__()
    row = store.find("exhibition", 4)
    assert row["可排期"] is True
    periods = client.get("/api/exhibition/4/periods").json()["periods"]
    assert periods[0]["state"] == "pending"
    assert periods[0]["schedulable"] == 1


def test_migration_is_idempotent_across_restarts():
    store.__init__()
    store.__init__()
    periods = client.get("/api/exhibition/1/periods").json()["periods"]
    assert len(periods) == 1
    row = store.find("exhibition", 1)
    assert row["迁移前展期起止"] == "2024-06-01至2024-08-31"


def test_migration_marks_ambiguous_text_without_schedulable_period():
    result = post("/api/exhibition", {"values": {
        "展览名称": "旧展期待修订", "展期起止": "2025年下半年",
        "参展作品": "青花缠枝莲纹梅瓶", "artifact_id": 1,
    }})
    entry = result["entry"]
    assert entry["status"] == "草稿"
    assert entry["展期核对状态"] == "待修订"
    assert entry["可排期"] is False
    assert entry["展期起止原文"] == "2025年下半年"
    periods = client.get(f"/api/exhibition/{entry['id']}/periods").json()["periods"]
    assert periods[0]["start_date"] is None
    assert periods[0]["schedulable"] == 0
    assert periods[0]["original_text"] == "2025年下半年"


def test_parser_rejects_ambiguous_formats():
    assert parse_period_text("2024-06-01至2024-08-31").ok is True
    assert parse_period_text("2024/6/1 - 2024/8/31").ok is True
    assert parse_period_text("2024年6月1日—2024年8月31日").ok is True
    for raw in [
        "2024-06-01",
        "2024-06-01至2024-08-31（延期）",
        "2024-06-01至2024-08-31；2024-09-01至2024-09-30",
        "2024-08-31至2024-06-01",
        "2025年下半年",
        "",
    ]:
        assert parse_period_text(raw).ok is False, raw


# ==================== 已结束展览回查 ====================


def test_ended_exhibition_history_returns_published_dates_and_link():
    payload = client.get("/api/exhibition/1/history").json()
    assert payload["ended"] is True
    assert payload["published"]["start_date"] == "2024-06-01"
    assert payload["published"]["end_date"] == "2024-08-31"
    assert payload["published"]["original_text"] == "2024-06-01至2024-08-31"
    assert payload["pre_migration"]["展期起止"] == "2024-06-01至2024-08-31"
    assert payload["pre_migration"]["artifact_id"] == 1
    assert payload["artifact"]["id"] == 1
    assert payload["artifact"]["name"] == "青花缠枝莲纹梅瓶"
    assert payload["registration_no"] == "EXHI-0001"


# ==================== 切换期间：E1 等待、E2 重叠、重启后继续 ====================


def test_legacy_e1_waits_then_overlapping_e2_then_confirm_by_code_after_restart():
    e1 = create_exhibition("旧格式 E1", "2025年下半年", 1)
    assert e1["展期核对状态"] == "待修订"
    code1 = e1["registration_no"]

    submitted = post(f"/api/exhibition/{e1['id']}/actions", {"action": "提交确认"})
    assert submitted["ok"] is True
    assert submitted["entry"]["status"] == "待确认"
    assert submitted["entry"]["可排期"] is False
    # 歧义展期不得被默认成一段可签出档期。
    blocked = post(f"/api/exhibition/by-code/{code1}/actions", {"action": "确认展览"})
    assert blocked["ok"] is False
    assert "无法核验" in blocked["message"]

    e2 = create_exhibition("E2", "2099-02-01至2099-03-31", 1)
    post(f"/api/exhibition/{e2['id']}/actions", {"action": "提交确认"})
    confirmed = post(f"/api/exhibition/{e2['id']}/actions", {"action": "确认展览"})
    assert confirmed["ok"] is True

    # 重启数据库后用原编号继续修订并确认 E1。
    store.__init__()
    revised = post(f"/api/exhibition/by-code/{code1}/actions", {
        "action": "修订展期", "values": {"展期开始": "2099-01-01", "展期结束": "2099-04-01"},
    })
    assert revised["ok"] is True
    assert revised["entry"]["展期起止原文"] == "2099-01-01至2099-04-01"
    assert revised["entry"]["展期原文"] == "2025年下半年"
    assert revised["entry"]["上一展期原文"] == "2025年下半年"
    assert revised["entry"]["可排期"] is True

    # E2 已为该作品登记借出；E1 覆盖相同日期时迟到回执仍可确认，
    # 但确认本身不生成借出，接续版本也拿不到第二笔借出。
    loan = post("/api/artifact/1/actions", {"action": "登记借出", "values": {"exhibition_id": e2["registration_no"]}})
    assert loan["ok"] is True
    late = post(f"/api/exhibition/by-code/{code1}/actions", {"action": "确认展览"})
    assert late["ok"] is True
    assert late["entry"]["status"] == "已确认"
    assert "已有借出" in late["entry"]["借出重叠提示"]

    duplicate = post("/api/artifact/1/actions", {
        "action": "登记借出", "values": {"exhibition_id": code1},
    })
    assert duplicate["ok"] is False
    assert "两笔覆盖相同日期的借出" in duplicate["message"]

    # 还件后同一件作品才能重新借出。
    returned = post("/api/artifact/1/actions", {"action": "登记还件"})
    assert returned["ok"] is True
    reborrow = post("/api/artifact/1/actions", {"action": "登记借出", "values": {"exhibition_id": code1}})
    assert reborrow["ok"] is True

    history = client.get(f"/api/exhibition/{e1['id']}/history").json()
    versions = history["versions"]
    assert [v["version"] for v in versions] == [1, 2]
    assert versions[0]["state"] == "ambiguous"
    assert versions[0]["original_text"] == "2025年下半年"
    assert versions[1]["state"] == "confirmed"
    assert versions[1]["start_date"] == "2099-01-01"

    loans = client.get("/api/artifact/1").json()["loans"]
    assert len(loans) == 2
    by_code = {loan["registration_no"]: loan for loan in loans}
    assert by_code[e2["registration_no"]]["status"] == "已还件"
    assert by_code[code1]["status"] == "借出中"
    assert by_code[code1]["start_date"] == "2099-01-01"


def test_ambiguous_latest_version_blocks_confirming_older_schedulable_version():
    entry = create_exhibition("歧义挡住旧版本", "2099-11-01至2099-12-31", 1)
    first_id = entry["id"]
    post(f"/api/exhibition/{first_id}/actions", {"action": "提交确认"})
    # 再提交一次无法核验的展期：最新版本是歧义的，不能借旧版本蒙混确认。
    submitted = post(f"/api/exhibition/{first_id}/actions", {
        "action": "提交确认", "values": {"展期起止": "2099年年底"},
    })
    assert submitted["ok"] is True
    assert submitted["entry"]["可排期"] is False
    blocked = post(f"/api/exhibition/{first_id}/actions", {"action": "确认展览"})
    assert blocked["ok"] is False
    assert "无法核验" in blocked["message"]


def test_late_receipt_does_not_create_second_loan_overlapping_adjusted_one():
    e1 = create_exhibition("迟回执 E1", "2026-12-05至2027-01-10", 3)
    code1 = e1["registration_no"]
    post(f"/api/exhibition/{e1['id']}/actions", {"action": "提交确认"})

    e2 = create_exhibition("调整后 E2", "2026-12-20至2027-02-10", 3)
    post(f"/api/exhibition/{e2['id']}/actions", {"action": "提交确认"})
    assert post(f"/api/exhibition/{e2['id']}/actions", {"action": "确认展览"})["ok"] is True
    assert post("/api/artifact/3/actions", {
        "action": "登记借出", "values": {"exhibition_id": e2["registration_no"]},
    })["ok"] is True

    store.__init__()
    late = post(f"/api/exhibition/by-code/{code1}/actions", {"action": "确认展览"})
    assert late["ok"] is True
    assert "已有借出" in late["entry"]["借出重叠提示"]

    duplicate = post("/api/artifact/3/actions", {
        "action": "登记借出", "values": {"exhibition_id": code1},
    })
    assert duplicate["ok"] is False
    assert "两笔覆盖相同日期的借出" in duplicate["message"]
    loans = client.get("/api/artifact/3").json()["loans"]
    assert len(loans) == 1
    assert loans[0]["registration_no"] == e2["registration_no"]


def test_repeated_confirmation_is_idempotent():
    e1 = create_exhibition("重复回执展", "2099-05-01至2099-06-30", 2)
    post(f"/api/exhibition/{e1['id']}/actions", {"action": "提交确认"})
    first = post(f"/api/exhibition/{e1['id']}/actions", {"action": "确认展览"})
    assert first["ok"] is True
    first_version = first["entry"]["period_version"]

    replay = post(f"/api/exhibition/by-code/{e1['registration_no']}/actions", {"action": "确认展览"})
    assert replay["ok"] is True
    assert replay["entry"]["period_version"] == first_version

    periods = client.get(f"/api/exhibition/{e1['id']}/periods").json()["periods"]
    assert len(periods) == 1


# ==================== 借出 / 还件 ====================


def test_artifact_loan_requires_confirmed_schedulable_period():
    pending = create_exhibition("待确认展", "2099-07-01至2099-08-31", 3)
    result = post("/api/artifact/3/actions", {
        "action": "登记借出", "values": {"exhibition_id": pending["registration_no"]},
    })
    assert result["ok"] is False
    assert "没有可排期的有效展期" in result["message"]

    confirmed = create_exhibition("可借展", "2099-07-01至2099-08-31", 3)
    post(f"/api/exhibition/{confirmed['id']}/actions", {"action": "提交确认"})
    post(f"/api/exhibition/{confirmed['id']}/actions", {"action": "确认展览"})
    result = post("/api/artifact/3/actions", {
        "action": "登记借出", "values": {"exhibition_id": confirmed["registration_no"]},
    })
    assert result["ok"] is True
    loans = client.get("/api/artifact/3").json()["loans"]
    assert len(loans) == 1
    assert loans[0]["status"] == "借出中"
    assert loans[0]["start_date"] == "2099-07-01"
    assert loans[0]["end_date"] == "2099-08-31"


def test_artifact_cannot_get_two_loans_covering_same_dates():
    first = create_exhibition("借出展 A", "2099-01-01至2099-03-31", 2)
    post(f"/api/exhibition/{first['id']}/actions", {"action": "提交确认"})
    post(f"/api/exhibition/{first['id']}/actions", {"action": "确认展览"})
    assert post("/api/artifact/2/actions", {
        "action": "登记借出", "values": {"exhibition_id": first["registration_no"]},
    })["ok"] is True

    second = create_exhibition("借出展 B", "2099-02-01至2099-04-30", 2)
    post(f"/api/exhibition/{second['id']}/actions", {"action": "提交确认"})
    post(f"/api/exhibition/{second['id']}/actions", {"action": "确认展览"})
    duplicate = post("/api/artifact/2/actions", {
        "action": "登记借出", "values": {"exhibition_id": second["registration_no"]},
    })
    assert duplicate["ok"] is False
    assert "两笔覆盖相同日期的借出" in duplicate["message"]

    loans = client.get("/api/artifact/2").json()["loans"]
    assert len(loans) == 1


def test_superseded_period_version_cannot_be_used_for_handover():
    exhibition = create_exhibition("版本接续展", "2099-01-01至2099-02-28", 3)
    code = exhibition["registration_no"]
    post(f"/api/exhibition/{exhibition['id']}/actions", {"action": "提交确认"})
    post(f"/api/exhibition/{exhibition['id']}/actions", {"action": "确认展览"})
    assert post("/api/artifact/3/actions", {
        "action": "登记借出", "values": {"exhibition_id": code, "period_version": "1"},
    })["ok"] is True
    assert post("/api/artifact/3/actions", {"action": "登记还件"})["ok"] is True

    post(f"/api/exhibition/{exhibition['id']}/actions", {
        "action": "修订展期", "values": {"展期开始": "2099-03-01", "展期结束": "2099-04-30"},
    })
    post(f"/api/exhibition/{exhibition['id']}/actions", {"action": "确认展览"})

    stale = post("/api/artifact/3/actions", {
        "action": "登记借出", "values": {"exhibition_id": code, "period_version": "1"},
    })
    assert stale["ok"] is False
    assert "不是可排期的有效展期" in stale["message"]
    assert post("/api/artifact/3/actions", {
        "action": "登记借出", "values": {"exhibition_id": code, "period_version": "2"},
    })["ok"] is True


def test_artifact_return_and_repeat_return():
    exhibition = create_exhibition("还件展", "2099-09-01至2099-10-31", 1)
    post(f"/api/exhibition/{exhibition['id']}/actions", {"action": "提交确认"})
    post(f"/api/exhibition/{exhibition['id']}/actions", {"action": "确认展览"})
    loan = post("/api/artifact/1/actions", {
        "action": "登记借出", "values": {"exhibition_id": exhibition["registration_no"]},
    })
    assert loan["ok"] is True

    returned = post("/api/artifact/1/actions", {"action": "登记还件", "values": {"returned_date": "2099-10-01"}})
    assert returned["ok"] is True
    loans = client.get("/api/artifact/1").json()["loans"]
    assert loans[0]["status"] == "已还件"
    assert loans[0]["returned_date"] == "2099-10-01"

    again = post("/api/artifact/1/actions", {"action": "登记还件"})
    assert again["ok"] is False


def test_artifact_history_lists_loans_and_original_exhibition_text():
    payload = client.get("/api/artifact/1/history").json()
    assert payload["artifact_name"] == "青花缠枝莲纹梅瓶"
    assert payload["artifact_status_verified"] is True
    assert payload["loans"] == []


def test_artifact_loan_options_only_expose_confirmed_periods():
    payload = client.get("/api/artifact/1/loans").json()
    codes = {item["registration_no"] for item in payload["periods"]}
    assert "EXHI-0001" in codes
    # 待确认的展项（id 4）未确认展期，不应出现在可借出选项里。
    assert "EXHI-0004" not in codes
