"""仿真核心与 HTTP 接口的单元测试。"""

import math

import pytest

from app.simulator import PAGE_SIZE, find_waterlines, simulate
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


# ---------- 分页回放与空档快进 ----------

def _key_metrics(r):
    return (r.feasible, r.dropped, r.peak_queue, r.pause_events,
            r.last_dequeue_tick, r.horizon, r.reason, r.overflow_tick)


def test_paged_replay_metrics_and_rows_match_full_simulation():
    # 各页用相同参数重跑：整轮指标、终止拍与逐拍字段必须与原仿真一致
    kw = dict(C=12, S=3, R=1, D=4, arrivals=[8, 0, 0, 6, 0, 0, 4], L=0, H=2)
    full = simulate(**kw, capture=True)
    pages = math.ceil(full.horizon / PAGE_SIZE)
    stitched = []
    for pg in range(1, pages + 1):
        pr = simulate(**kw, capture=True, page=pg, page_size=PAGE_SIZE)
        assert _key_metrics(pr) == _key_metrics(full)
        lo, hi = (pg - 1) * PAGE_SIZE + 1, pg * PAGE_SIZE
        # 窗口内的回放行与全量回放逐行相等（字段完全一致）
        assert pr.replay == [row for row in full.replay if lo <= row["tick"] <= hi]
        assert len(pr.replay) <= PAGE_SIZE
        stitched.extend(pr.replay)
    # 窗口内行不丢；窗口外只少空拍，所有保留行的拍号/字段与全量一致
    full_by_tick = {row["tick"]: row for row in full.replay}
    for row in stitched:
        assert full_by_tick[row["tick"]] == row
    assert all(row["tick"] <= full.horizon for row in stitched)


def test_idle_span_outside_page_is_jumped_frames_and_signals_keep_timing():
    # 两批帧间隔 500 拍空窗、D=60。语义：
    #  - 所查页窗口「之前」的连续空拍被整体快进（不逐拍空转、不生成行）；
    #  - 所查页窗口内的每一拍照常逐拍保留（含窗口内的空拍）；
    #  - 在途帧与挂起信号仍按原登记拍到达。
    arr = [5] + [0] * 500 + [5]
    kw = dict(C=50, S=2, R=1, D=60, arrivals=arr, L=0, H=2)
    full = simulate(**kw, capture=True)
    total_pages = math.ceil(full.horizon / PAGE_SIZE)
    assert total_pages == 4
    page_rows = {}
    for pg in range(1, total_pages + 1):
        pr = simulate(**kw, capture=True, page=pg)
        assert _key_metrics(pr) == _key_metrics(full)
        # 每页窗口内的行与全量回放对应窗口逐行相等，且行数不超过页大小
        lo, hi = (pg - 1) * PAGE_SIZE + 1, pg * PAGE_SIZE
        assert pr.replay == [row for row in full.replay if lo <= row["tick"] <= hi]
        assert len(pr.replay) <= PAGE_SIZE
        page_rows[pg] = pr.replay

    # 第 2 页（201-400 拍）整页落在空窗内：窗口内空拍逐拍保留，但全是空拍
    assert page_rows[2]
    assert all(
        row["sig_in"] == "" and row["link_in"] == 0 and row["new_in"] == 0
        and row["deq"] == 0 and row["emit"] == ""
        for row in page_rows[2]
    )
    # 第 3 页从窗口首拍 401 开始（窗口之前 201-400 的空档已被快进，未逐拍空转）
    assert page_rows[3][0]["tick"] == 401
    # 在途帧按原拍到达：第二批首帧 t502 发出，t562 到达，不被快进打乱
    t562 = next(row for row in page_rows[3] if row["tick"] == 562)
    assert t562["link_in"] == 2
    # 信号按原拍送达：找到一次 PAUSE 发出与它的送达拍，送达行确实存在且状态切换
    emit = next(row for row in full.replay if row["emit"] == "PAUSE")
    page_of_due = math.ceil(emit["emit_due"] / PAGE_SIZE)
    due_row = next(row for row in page_rows[page_of_due]
                   if row["tick"] == emit["emit_due"])
    assert due_row["sig_in"] == "PAUSE"
    assert due_row["up_paused"] is True


def test_idle_gap_before_requested_window_is_fast_forwarded():
    # 直接请求靠后的页：窗口之前的整段空窗不生成回放行、不逐拍空转，
    # 仿真直接跳到窗口首拍；指标仍与完整仿真一致。
    kw = dict(C=10, S=1, R=1, D=300, arrivals=[1], L=0, H=1)
    full = simulate(**kw, capture=True)
    # 第 2 页窗口为 201-400；第 2..200 拍既无进帧也无到达，属窗口前空窗
    p2 = simulate(**kw, capture=True, page=2)
    assert _key_metrics(p2) == _key_metrics(full)
    assert p2.replay  # 窗口内仍逐拍保留
    assert p2.replay[0]["tick"] == 201
    # 窗口之前的空拍（2..200）不出现在任何返回行里
    assert all(row["tick"] >= 201 for row in p2.replay)


def test_page_window_keeps_idle_ticks_inside():
    # 窗口内的空拍不做快进（每页最多 200 拍，窗口内逐拍保留）
    kw = dict(C=10, S=1, R=1, D=50, arrivals=[1], L=0, H=1)
    full = simulate(**kw, capture=True)
    p1 = simulate(**kw, capture=True, page=1)
    assert [r["tick"] for r in p1.replay] == list(range(1, min(PAGE_SIZE, full.horizon) + 1))
    assert len(p1.replay) <= PAGE_SIZE


def test_undelivered_signal_when_simulation_terminates_early():
    # 长延迟 + 小容量：第 11 拍丢帧终止，PAUSE 在 t11 发出、t21 才到，永远送不到
    r = simulate(C=3, S=5, R=1, D=10, arrivals=[8], L=0, H=1, page=1)
    assert r.feasible is False and r.dropped > 0
    emitted = [(row["tick"], row["emit_due"]) for row in r.replay if row["emit"]]
    assert emitted
    assert all(due > r.horizon for _, due in emitted)
    # 失败诊断仍然完整（单拍到达超过容量的必然丢帧诊断）
    assert r.reason and ("容量" in r.reason or "在途" in r.reason)


def test_r_zero_never_jumps_and_replay_matches_full():
    # R=0 保留逐拍稳态提前终止语义，分页结果与全量逐行一致
    kw = dict(C=50, S=3, R=0, D=1, arrivals=[2, 2, 2], L=0, H=1)
    full = simulate(**kw, capture=True)
    paged = simulate(**kw, capture=True, page=1)
    assert paged.replay == full.replay
    assert paged.horizon == full.horizon
    assert "永远无法排空" in paged.reason


def test_invalid_page_rejected():
    with pytest.raises(ValueError):
        simulate(C=8, S=3, R=1, D=2, arrivals=[4, 6], L=0, H=1, page=0)


def test_trial_api_paged_and_full_formats(client):
    body = dict(capacity=12, send_rate=3, drain_rate=1, delay=4,
                arrivals="8,0,0,6,0,0,4", low_watermark=0, high_watermark=2)
    # 不传 page：原格式完整回放
    full_resp = client.post("/api/trial", json=body)
    full_data = full_resp.get_json()
    assert full_resp.status_code == 200 and full_data["ok"]
    assert "page" not in full_data["result"]
    full = full_data["result"]
    assert len(full["replay"]) == full["horizon"]

    # 传 page：只回该页，带分页元数据
    p1_resp = client.post("/api/trial", json=dict(body, page=1))
    p1 = p1_resp.get_json()["result"]
    assert p1_resp.status_code == 200
    assert p1["page"] == 1 and p1["page_size"] == PAGE_SIZE
    assert p1["total_pages"] == math.ceil(full["horizon"] / PAGE_SIZE)
    assert len(p1["replay"]) <= PAGE_SIZE
    # 整轮指标与完整回放一致
    for k in ("feasible", "dropped", "peak_queue", "pause_events",
              "last_dequeue_tick", "horizon", "reason", "overflow_tick"):
        assert p1[k] == full[k]
    expected = [row for row in full["replay"] if row["tick"] <= PAGE_SIZE]
    assert p1["replay"] == expected

    # 页越界返回 400
    bad = client.post("/api/trial", json=dict(body, page=p1["total_pages"] + 1))
    assert bad.status_code == 400
    assert bad.get_json()["ok"] is False


def test_trial_api_long_delay_page_contains_only_queried_rows(client):
    # 长延迟（D=300）把信号/数据送达推到第 2 页之后：前端翻页只拿到本页行，
    # 服务端不把整轮回放塞回来；到达序列遵守最多 200 拍的输入约束
    body = dict(capacity=50, send_rate=2, drain_rate=1, delay=300,
                arrivals=",".join(["5"] + ["0"] * 199),
                low_watermark=0, high_watermark=2)
    resp = client.post("/api/trial", json=dict(body, page=2))
    data = resp.get_json()
    assert resp.status_code == 200 and data["ok"]
    r = data["result"]
    assert r["page"] == 2 and r["total_pages"] >= 2
    # 只回第 2 页窗口（201-400 拍）的行，窗口之前的空拍不在返回内容里
    assert all(row["tick"] > PAGE_SIZE for row in r["replay"])
    assert len(r["replay"]) <= PAGE_SIZE
    assert r["horizon"] > PAGE_SIZE   # 整轮指标仍覆盖全仿真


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
