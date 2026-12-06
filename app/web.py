"""Flask 单跳 PFC 水线试配页：路由与入参校验。"""

from __future__ import annotations

import math

from flask import Flask, jsonify, render_template, request

from .simulator import PAGE_SIZE, find_waterlines, simulate

app = Flask(__name__)

MAX_CAPACITY = 5000
MAX_ARRIVAL_LEN = 200
MAX_ARRIVAL_VALUE = 100000
MAX_RATE = 100000
MAX_PAGE = 10 ** 6


def _parse_params(data: dict) -> dict:
    errors: list[str] = []

    def _int(name: str, lo: int, hi: int):
        raw = data.get(name)
        try:
            val = int(raw)
        except (TypeError, ValueError):
            errors.append(f"参数 {name} 必须是整数，收到 {raw!r}")
            return None
        if not lo <= val <= hi:
            errors.append(f"参数 {name} 必须在 [{lo}, {hi}] 之间，收到 {val}")
            return None
        return val

    C = _int("capacity", 1, MAX_CAPACITY)
    S = _int("send_rate", 1, MAX_RATE)
    R = _int("drain_rate", 0, MAX_RATE)
    D = _int("delay", 1, MAX_RATE)

    raw_arr = data.get("arrivals", "")
    arrivals: list[int] = []
    if isinstance(raw_arr, str):
        parts = [p.strip() for p in raw_arr.replace("，", ",").split(",") if p.strip()]
    elif isinstance(raw_arr, list):
        parts = raw_arr
    else:
        parts = []
        errors.append("各拍进入上游的帧数格式不正确，应为逗号分隔的整数")
    if len(parts) > MAX_ARRIVAL_LEN:
        errors.append(f"到达序列最多 {MAX_ARRIVAL_LEN} 拍，收到 {len(parts)} 拍")
    for p in parts:
        try:
            v = int(p)
        except (TypeError, ValueError):
            errors.append(f"到达帧数必须是整数：{p!r}")
            continue
        if v < 0 or v > MAX_ARRIVAL_VALUE:
            errors.append(f"每拍到达帧数必须在 [0, {MAX_ARRIVAL_VALUE}] 之间：{v}")
        else:
            arrivals.append(v)
    if arrivals and sum(arrivals) == 0:
        errors.append("到达序列全为 0：没有帧需要仿真")

    return {"C": C, "S": S, "R": R, "D": D, "arrivals": arrivals, "errors": errors}


def _sim_payload(r) -> dict:
    return {
        "feasible": r.feasible,
        "dropped": r.dropped,
        "peak_queue": r.peak_queue,
        "pause_events": r.pause_events,
        "last_dequeue_tick": r.last_dequeue_tick,
        "horizon": r.horizon,
        "overflow_tick": r.overflow_tick,
        "reason": r.reason,
        "replay": r.replay,
        "params": {
            "C": r.C, "S": r.S, "R": r.R, "D": r.D,
            "L": r.L, "H": r.H,
        },
    }


@app.get("/")
def index():
    return render_template("index.html")


@app.post("/api/search")
def api_search():
    p = _parse_params(request.get_json(force=True, silent=True) or {})
    if p["errors"]:
        return jsonify({"ok": False, "errors": p["errors"]}), 400

    res = find_waterlines(p["C"], p["S"], p["R"], p["D"], p["arrivals"])
    if res.feasible:
        return jsonify({
            "ok": True,
            "feasible": True,
            "L": res.L,
            "H": res.H,
            "feasible_H": res.feasible_H,
            "min_capacity_needed": res.min_capacity_needed,
            "result": _sim_payload(res.best),
        })
    return jsonify({
        "ok": True,
        "feasible": False,
        "reason": res.reason,
        "min_capacity_needed": res.min_capacity_needed,
        "failure": _sim_payload(res.failure),
    })


@app.post("/api/trial")
def api_trial():
    data = request.get_json(force=True, silent=True) or {}
    p = _parse_params(data)
    if p["errors"]:
        return jsonify({"ok": False, "errors": p["errors"]}), 400
    try:
        L = int(data.get("low_watermark"))
        H = int(data.get("high_watermark"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "errors": ["水线 L、H 必须是整数"]}), 400
    if not (0 <= L < H <= p["C"]):
        return jsonify({
            "ok": False,
            "errors": [f"水线必须满足 0 <= L < H <= 容量 {p['C']}，收到 L={L}, H={H}"],
        }), 400

    # 可选 page（1 起）：不传则按原格式返回完整逐拍回放；
    # 传了则只生成并传回该页（每页 PAGE_SIZE 拍，按拍号定页）的回放行。
    page = None
    if data.get("page") is not None:
        try:
            page = int(data.get("page"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "errors": ["页码 page 必须是正整数"]}), 400
        if not 1 <= page <= MAX_PAGE:
            return jsonify({"ok": False, "errors": [f"页码 page 必须在 [1, {MAX_PAGE}] 之间"]}), 400

    r = simulate(
        p["C"], p["S"], p["R"], p["D"], p["arrivals"], L=L, H=H,
        capture=True, page=page, page_size=PAGE_SIZE,
    )
    payload = _sim_payload(r)
    if page is None:
        # 原格式：完整回放，保持既有调用方行为
        return jsonify({"ok": True, "result": payload})

    total_pages = max(1, math.ceil(r.horizon / PAGE_SIZE))
    if page > total_pages:
        return jsonify({
            "ok": False,
            "errors": [f"页码 {page} 超出总页数 {total_pages}（仿真止于第 {r.horizon} 拍）"],
        }), 400
    payload["page"] = page
    payload["page_size"] = PAGE_SIZE
    payload["total_pages"] = total_pages
    return jsonify({"ok": True, "result": payload})
