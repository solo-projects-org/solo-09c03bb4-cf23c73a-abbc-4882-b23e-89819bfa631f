"""换序重启与历史混序库：组键规范化迁移、缺样核对与换算一致性。

场景：
- 只调换 COMMON_QUESTIONS 题号顺序重启（沿用原数据卷），试算不得误报缺样；
- 旧库混有多种题号顺序的组键时，启动迁移要合计同卷、同组、同总分的人数；
- 迁移中断保留原数据，可用原数据卷重试；
- 跨卷/跨组更正只移动该考生的一份计数。
"""
from __future__ import annotations

import os
import sqlite3
import tempfile

import pytest

_TMP = tempfile.mkdtemp(prefix="equate-reorder-")
os.environ["DATABASE_URL"] = os.path.join(_TMP, "reorder.db")
os.environ["COMMON_QUESTIONS"] = "q1,q2"

from app import config  # noqa: E402

config.common_questions.cache_clear()
config.database_url.cache_clear()

from fastapi.testclient import TestClient  # noqa: E402

from app.db import init_db  # noqa: E402
from app.main import app  # noqa: E402

REF_BODY = {
    "paper_a_cutoff": 100,
    "reference_groups": [
        {"common_scores": {"q1": 60, "q2": 70}, "reference_count": 1000},
        {"common_scores": {"q1": 80, "q2": 90}, "reference_count": 2000},
    ],
}

# 规范组键（按题号排序）与旧版本在 "q2,q1" 顺序下写出的换序键
CANON_G1 = '[["q1", 60], ["q2", 70]]'
CANON_G2 = '[["q1", 80], ["q2", 90]]'
SWAPPED_G1 = '[["q2", 70], ["q1", 60]]'
SWAPPED_G2 = '[["q2", 90], ["q1", 80]]'


@pytest.fixture()
def client() -> TestClient:
    os.environ["COMMON_QUESTIONS"] = "q1,q2"
    config.common_questions.cache_clear()
    for suffix in ("", "-wal", "-shm"):
        p = os.environ["DATABASE_URL"] + suffix
        if os.path.exists(p):
            os.remove(p)
    with TestClient(app) as c:
        yield c
    # 还原默认配置，避免污染后续测试模块
    os.environ["COMMON_QUESTIONS"] = "q1"
    config.common_questions.cache_clear()


def _rec(client, exam_id, paper, total, q1, q2):
    resp = client.post(
        "/records",
        json={
            "exam_id": exam_id,
            "paper": paper,
            "total_score": total,
            "common_scores": {"q1": q1, "q2": q2},
        },
    )
    assert resp.status_code == 200
    return resp


def _seed(client):
    """44 人样本：甲卷 g1 90×4/110×6、g2 100×9/120×3；乙卷 g1 80×3/100×7、g2 90×6/110×6。"""
    for i in range(1, 5):
        _rec(client, f"A{i}", "A", 90, 60, 70)
    for i in range(5, 11):
        _rec(client, f"A{i}", "A", 110, 60, 70)
    for i in range(11, 20):
        _rec(client, f"A{i}", "A", 100, 80, 90)
    for i in range(20, 23):
        _rec(client, f"A{i}", "A", 120, 80, 90)
    for i in range(1, 4):
        _rec(client, f"B{i}", "B", 80, 60, 70)
    for i in range(4, 11):
        _rec(client, f"B{i}", "B", 100, 60, 70)
    for i in range(11, 17):
        _rec(client, f"B{i}", "B", 90, 80, 90)
    for i in range(17, 23):
        _rec(client, f"B{i}", "B", 110, 80, 90)


def _restart_with(order: str) -> None:
    """模拟只调换 COMMON_QUESTIONS 顺序的重启：清配置缓存并重跑启动迁移。"""
    os.environ["COMMON_QUESTIONS"] = order
    config.common_questions.cache_clear()
    init_db()


def _dump(table: str) -> list[tuple]:
    conn = sqlite3.connect(os.environ["DATABASE_URL"])
    try:
        if table == "examinees":
            rows = conn.execute(
                "SELECT exam_id, paper, total_score, group_key FROM examinees "
                "ORDER BY exam_id"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT paper, group_key, total_score, headcount FROM score_summary "
                "ORDER BY paper, group_key, total_score"
            ).fetchall()
        return [tuple(r) for r in rows]
    finally:
        conn.close()


def _make_legacy_mixed() -> None:
    """模拟旧版本在 "q2,q1" 顺序下写过的库：部分考生组键与汇总格为换序写法。"""
    conn = sqlite3.connect(os.environ["DATABASE_URL"])
    try:
        for exam_id in ("A1", "A2", "A3", "B1", "B2", "A11", "B11"):
            paper, total, old_key = conn.execute(
                "SELECT paper, total_score, group_key FROM examinees WHERE exam_id = ?",
                (exam_id,),
            ).fetchone()
            new_key = {CANON_G1: SWAPPED_G1, CANON_G2: SWAPPED_G2}[old_key]
            conn.execute(
                "UPDATE examinees SET group_key = ?, common_json = ? WHERE exam_id = ?",
                (new_key, new_key, exam_id),
            )
            conn.execute(
                "UPDATE score_summary SET headcount = headcount - 1 "
                "WHERE paper = ? AND group_key = ? AND total_score = ?",
                (paper, old_key, total),
            )
            conn.execute("DELETE FROM score_summary WHERE headcount = 0")
            conn.execute(
                "INSERT INTO score_summary (paper, group_key, total_score, headcount) "
                "VALUES (?, ?, ?, 1) "
                "ON CONFLICT(paper, group_key, total_score) "
                "DO UPDATE SET headcount = headcount + 1",
                (paper, new_key, total),
            )
        conn.commit()
    finally:
        conn.close()


def test_reorder_restart_keeps_groups_and_results(client):
    _seed(client)
    before = client.post("/trials/equate", json=REF_BODY)
    assert before.status_code == 200
    assert before.json()["paper_b_equivalent_score"] == 100
    assert before.json()["paper_a_cumulative_ratio"] == pytest.approx(19 / 30)

    # 只调换题号顺序重启，沿用原数据卷
    _restart_with("q2,q1")
    assert client.get("/health").json()["common_questions"] == ["q2", "q1"]

    # 修复前此处 409 误报缺样；修复后同一份参考组合计结果出数一致
    after = client.post("/trials/equate", json=REF_BODY)
    assert after.status_code == 200
    assert after.json()["paper_b_equivalent_score"] == 100
    assert after.json()["paper_a_cumulative_ratio"] == pytest.approx(19 / 30)

    # 换序后补录同组成绩：归入同一组而不是另起一组
    resp = _rec(client, "A23", "A", 105, 60, 70)
    assert resp.json()["group_key"] == CANON_G1
    summary = client.get("/summary").json()
    g1_a = {
        i["total_score"]: i["headcount"]
        for i in summary["items"]
        if i["paper"] == "A" and i["common_scores"] == {"q1": 60, "q2": 70}
    }
    assert g1_a == {90: 4, 105: 1, 110: 6}

    # 试算使用合并后的全部样本：F_A(100) = 1/3×4/11 + 2/3×9/12 = 41/66
    merged = client.post("/trials/equate", json=REF_BODY).json()
    assert merged["paper_a_cumulative_ratio"] == pytest.approx(41 / 66)
    assert merged["paper_b_equivalent_score"] == 100

    # 再换回 q1,q2 重启，依然正确出数（迁移幂等）
    _restart_with("q1,q2")
    again = client.post("/trials/equate", json=REF_BODY)
    assert again.status_code == 200
    assert again.json()["paper_a_cumulative_ratio"] == pytest.approx(41 / 66)


def test_legacy_mixed_order_db_merged_on_startup(client):
    _seed(client)
    _make_legacy_mixed()
    # 混序旧库：同一逻辑组存在两种写法的组键
    keys_before = {row[3] for row in _dump("examinees")}
    assert {CANON_G1, SWAPPED_G1, CANON_G2, SWAPPED_G2} <= keys_before

    # 启动迁移：组键规范化，同卷同组同总分人数合计
    init_db()
    keys_after = {row[3] for row in _dump("examinees")}
    assert keys_after == {CANON_G1, CANON_G2}

    summary = client.get("/summary").json()
    assert summary["examinee_count"] == 44
    assert sum(i["headcount"] for i in summary["items"]) == 44
    g1_a = {
        i["total_score"]: i["headcount"]
        for i in summary["items"]
        if i["paper"] == "A" and i["common_scores"] == {"q1": 60, "q2": 70}
    }
    assert g1_a == {90: 4, 110: 6}  # 1 规范 + 3 换序 合计为 4

    # 迁移后试算与全量规范库一致
    resp = client.post("/trials/equate", json=REF_BODY)
    assert resp.status_code == 200
    assert resp.json()["paper_a_cumulative_ratio"] == pytest.approx(19 / 30)
    assert resp.json()["paper_b_equivalent_score"] == 100

    # 迁移幂等：重复执行不再改动数据
    snapshot = (_dump("examinees"), _dump("score_summary"))
    init_db()
    assert (_dump("examinees"), _dump("score_summary")) == snapshot


def test_migration_interrupted_keeps_original_and_retryable(client, monkeypatch):
    _seed(client)
    _make_legacy_mixed()
    before = (_dump("examinees"), _dump("score_summary"))

    # 让迁移在改写中途失败，模拟修复过程被中断
    from app import db as db_module

    real_canonicalize = db_module.canonicalize_group_key
    calls = {"n": 0}

    def flaky(group_key):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("simulated crash mid-migration")
        return real_canonicalize(group_key)

    monkeypatch.setattr(db_module, "canonicalize_group_key", flaky)
    with pytest.raises(RuntimeError, match="simulated crash"):
        init_db()
    monkeypatch.undo()

    # 事务整体回滚：原数据卷原样保留（混序键仍在）
    assert (_dump("examinees"), _dump("score_summary")) == before

    # 用原数据卷重试：迁移成功，人数合计、试算正确
    init_db()
    assert {row[3] for row in _dump("examinees")} == {CANON_G1, CANON_G2}
    summary = client.get("/summary").json()
    assert summary["examinee_count"] == 44
    assert sum(i["headcount"] for i in summary["items"]) == 44
    resp = client.post("/trials/equate", json=REF_BODY)
    assert resp.status_code == 200
    assert resp.json()["paper_b_equivalent_score"] == 100


def test_cross_paper_cross_group_correction_moves_one_count(client):
    _seed(client)
    before_items = {
        (i["paper"], tuple(sorted(i["common_scores"].items())), i["total_score"]): i[
            "headcount"
        ]
        for i in client.get("/summary").json()["items"]
    }

    # 跨卷又跨组更正：A1 从 (甲卷, g1, 90) 改为 (乙卷, g2, 115)
    resp = client.post(
        "/records",
        json={
            "exam_id": "A1",
            "paper": "B",
            "total_score": 115,
            "common_scores": {"q1": 80, "q2": 90},
        },
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["corrected"] is True
    assert payload["previous"]["paper"] == "A"
    assert payload["previous"]["total_score"] == 90

    summary = client.get("/summary").json()
    after_items = {
        (i["paper"], tuple(sorted(i["common_scores"].items())), i["total_score"]): i[
            "headcount"
        ]
        for i in summary["items"]
    }
    g1 = (("q1", 60), ("q2", 70))
    g2 = (("q1", 80), ("q2", 90))
    # 只移动该考生的一份计数：旧格 -1、新格 +1，其余格子不变
    assert after_items[("A", g1, 90)] == before_items[("A", g1, 90)] - 1
    assert after_items[("B", g2, 115)] == 1
    for key, count in before_items.items():
        if key not in (("A", g1, 90),):
            assert after_items[key] == count, key
    assert summary["examinee_count"] == 44
    assert sum(after_items.values()) == 44

    # 考生记录反映最新值
    got = client.get("/records/A1").json()
    assert got["paper"] == "B"
    assert got["total_score"] == 115
    assert got["common_scores"] == {"q1": 80, "q2": 90}
