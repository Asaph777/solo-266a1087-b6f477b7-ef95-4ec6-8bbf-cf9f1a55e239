"""仿真核心与 HTTP 接口的单元测试。"""

import pytest

from app.simulator import find_waterlines, simulate
from app.web import app


# ---------- 手算基准：D=1，信号/数据都延迟 1 拍 ----------

def test_hand_traced_delay1_c7_s3_r1_d1():
    # 手算：arrivals=[4,6]，C=7，S=3，R=1，D=1，水线 (L=0,H=3)
    # 注：C=6 时 t4 会丢 1 帧（t3 在途 3 帧 + 队列 4 > 6），故无损下限是 C=7
    r = simulate(C=7, S=3, R=1, D=1, arrivals=[4, 6], L=0, H=3, capture=True)
    assert r.feasible is True
    assert r.dropped == 0
    assert r.peak_queue == 7          # t4 入队后瞬间打满容量
    assert r.pause_events == 1
    assert r.last_dequeue_tick == 12

    rows = {row["tick"]: row for row in r.replay}
    # t1: 无信号，上游发3帧（滞留1），数据 t2 才到；本拍队列空不发信号
    assert rows[1]["up_sent"] == 3
    assert rows[1]["up_backlog_after"] == 1
    assert rows[1]["link_in"] == 0
    # t2: t1 发的 3 帧到达，出队 1 后 q=2 < H=3，不发 PAUSE
    assert rows[2]["link_in"] == 3
    assert rows[2]["q_after_deq"] == 2
    assert rows[2]["emit"] == ""
    # t3: 再到 3 帧，入队 5，出队 1 后 q=4 >= H，t4 发 PAUSE
    assert rows[3]["q_after_in"] == 5
    assert rows[3]["emit"] == "PAUSE"
    assert rows[3]["emit_due"] == 4
    # t4: PAUSE 到达上游（本拍一帧不发，1 帧继续滞留）；t3 发的 3 帧仍到达
    assert rows[4]["sig_in"] == "PAUSE"
    assert rows[4]["up_paused"] is True
    assert rows[4]["up_sent"] == 0
    assert rows[4]["link_in"] == 3
    assert rows[4]["q_after_in"] == 7      # 入队后瞬间打满容量
    assert rows[4]["dropped"] == 0
    # 队列降到 0 的 t10 才 RESUME，t11 到达上游
    assert rows[10]["emit"] == "RESUME"
    assert rows[10]["emit_due"] == 11
    assert rows[11]["sig_in"] == "RESUME"
    # 上游恢复后把滞留的 1 帧发出，t12 到达并出队
    assert rows[11]["up_sent"] == 1
    assert rows[12]["link_in"] == 1
    assert rows[12]["deq"] == 1


def test_c6_same_trace_does_drop_one():
    # 容量小 1 帧：t4 在途 3 帧到达时只剩 2 个空位，丢 1 帧
    r = simulate(C=6, S=3, R=1, D=1, arrivals=[4, 6], L=0, H=3)
    assert r.feasible is False
    assert r.dropped == 1
    assert r.overflow_tick == 4


def test_no_solution_single_burst_exceeds_capacity():
    # 单拍进入 10 帧、S=3、D=2：PAUSE 在 t3 发出、t5 到上游，
    # 无损最小峰值出现在 t5（q=4 再到 3 帧 => 7），C=5 在 t5 丢 2 帧
    res = find_waterlines(C=5, S=3, R=1, D=2, arrivals=[10, 0, 0])
    assert res.feasible is False
    assert res.min_capacity_needed == 7
    assert res.failure.dropped == 2
    assert res.failure.overflow_tick == 5
    assert "容量" in res.reason or "在途" in res.reason


def test_same_burst_solvable_with_larger_capacity():
    res = find_waterlines(C=10, S=3, R=1, D=2, arrivals=[10, 0, 0])
    assert res.feasible is True
    assert res.best.feasible is True
    assert res.best.dropped == 0
    # 共 10 帧：t3 起开始出队，最后出队在第 12 拍
    assert res.best.last_dequeue_tick == 12
    assert res.best.peak_queue <= 10


def test_r_zero_always_infeasible():
    res = find_waterlines(C=50, S=3, R=0, D=1, arrivals=[2, 2, 2])
    assert res.feasible is False
    assert "R=0" in res.reason
    assert res.failure is not None
    # 稳态提前终止：回放只有 3 拍，不会傻跑到 max_ticks
    assert res.failure.horizon == 3
    assert res.failure.feasible is False
    assert "永远无法排空" in res.failure.reason


def test_search_picks_lossless_waterlines_default_example():
    # 页面默认示例必须有解；最小可行 H=1 会真正触发 PAUSE
    res = find_waterlines(C=8, S=3, R=1, D=2, arrivals=[4, 6, 0, 0, 0, 0])
    assert res.feasible is True
    assert 0 <= res.L < res.H <= 8
    assert res.H == min(res.feasible_H)
    assert res.best.dropped == 0
    assert res.best.peak_queue <= 8
    assert res.best.pause_events >= 1
    assert res.best.last_dequeue_tick == 12


def test_d_zero_rejected_and_watermark_validation():
    with pytest.raises(ValueError):
        simulate(C=8, S=3, R=1, D=1, arrivals=[1], L=2, H=2)
    with pytest.raises(ValueError):
        simulate(C=8, S=3, R=1, D=1, arrivals=[1], L=0, H=9)


def test_higher_waterline_monotonic_feasibility():
    # L=0 时可行 H 集合应为连续区间
    res = find_waterlines(C=12, S=4, R=2, D=2, arrivals=[8, 8, 0, 0, 0])
    assert res.feasible
    assert res.feasible_H == list(range(1, max(res.feasible_H) + 1))
    # 选出的 H 是最小可行值（保护余量最大），L 是该 H 下最大可行值
    assert res.H == min(res.feasible_H)
    confirm = simulate(C=12, S=4, R=2, D=2, arrivals=[8, 8, 0, 0, 0],
                       L=res.L, H=res.H)
    assert confirm.feasible


def test_no_pause_needed_when_drain_keeps_up():
    # 出队能力 >= 发送能力，队列永远不会触及高水线（H 取 1 时也不丢）
    r = simulate(C=4, S=1, R=1, D=1, arrivals=[3, 3, 3], L=0, H=4)
    assert r.feasible
    assert r.pause_events == 0
    assert r.dropped == 0


# ---------- HTTP 接口 ----------

@pytest.fixture()
def client():
    app.config["TESTING"] = True
    return app.test_client()


def test_api_search_success(client):
    resp = client.post("/api/search", json={
        "capacity": 8, "send_rate": 3, "drain_rate": 1, "delay": 2,
        "arrivals": "4,6,0,0,0,0",
    })
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] and data["feasible"]
    assert data["result"]["dropped"] == 0
    assert data["result"]["peak_queue"] <= 8
    assert data["result"]["last_dequeue_tick"] == 12
    assert len(data["result"]["replay"]) >= 12


def test_api_search_infeasible(client):
    resp = client.post("/api/search", json={
        "capacity": 5, "send_rate": 3, "drain_rate": 1, "delay": 2,
        "arrivals": "10,0,0",
    })
    data = resp.get_json()
    assert data["ok"] and data["feasible"] is False
    assert data["failure"]["dropped"] > 0
    assert data["failure"]["replay"]


def test_api_trial_manual(client):
    resp = client.post("/api/trial", json={
        "capacity": 7, "send_rate": 3, "drain_rate": 1, "delay": 1,
        "arrivals": [4, 6], "low_watermark": 0, "high_watermark": 3,
    })
    data = resp.get_json()
    assert data["ok"]
    assert data["result"]["feasible"] is True
    assert data["result"]["peak_queue"] == 7
    assert data["result"]["last_dequeue_tick"] == 12


def test_api_trial_bad_watermarks(client):
    resp = client.post("/api/trial", json={
        "capacity": 5, "send_rate": 3, "drain_rate": 1, "delay": 1,
        "arrivals": "1,1", "low_watermark": 4, "high_watermark": 4,
    })
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_api_validation_errors(client):
    resp = client.post("/api/search", json={
        "capacity": -1, "send_rate": 0, "drain_rate": 1, "delay": 0,
        "arrivals": "x,1",
    })
    assert resp.status_code == 400
    errs = resp.get_json()["errors"]
    assert any("capacity" in e for e in errs)
    assert any("delay" in e for e in errs)
    assert any("整数" in e for e in errs)


def test_index_page(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "PFC" in resp.get_data(as_text=True)
