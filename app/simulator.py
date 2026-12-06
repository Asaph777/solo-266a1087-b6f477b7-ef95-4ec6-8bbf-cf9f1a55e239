"""单跳 PFC 水线试配的离散拍仿真核心。

拍 (tick) 从 1 开始计数。每个拍严格按以下顺序处理：

1. 若本拍有控制信号到达上游，上游先切换「发送 / 暂停」状态；
2. 上游把本拍新进入的帧与此前滞留的帧合并，按每拍发送上限 S 发入链路；
   暂停状态下一帧不发，未发出的帧全部留在上游；
3. 链路上 D 拍前发出的数据帧到达交换机接收队列，队列装不下的部分记为丢帧；
4. 交换机按每拍出队上限 R 出队；
5. 出队后按高/低水线决定本拍末是否发出 PAUSE / RESUME 信号，
   信号同样经过 D 拍单程延迟后才到达上游。

数据帧与控制信号使用同一个单程延迟 D，符合题目「都按该延迟到达」的要求。

分页回放（page/page_size）：长延迟场景下相邻事件之间可能隔着大量空拍。
分页模式下，落在所查页窗口之外的连续空拍会被整体快进（直接跳到下一事件
拍），在途帧与挂起信号仍按原登记拍到达，因此逐拍字段、整轮指标、终止拍与
失败诊断与逐拍仿真完全一致；窗口内的每一拍照常逐拍生成回放行。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

PAUSE = "PAUSE"
RESUME = "RESUME"

# 手动试配回放每页最多拍数（也是服务端单次生成/传回的回放行上限）
PAGE_SIZE = 200


@dataclass
class SimResult:
    # 输入参数回显
    C: int
    S: int
    R: int
    D: int
    L: int
    H: int
    arrivals: list[int]

    # 结果指标
    feasible: bool                      # 无丢帧且最终排空
    dropped: int
    peak_queue: int                     # 队列峰值（按入队后瞬间占用统计）
    pause_events: int                   # 交换机发出 PAUSE 的次数（下降沿计数）
    last_dequeue_tick: Optional[int]    # 最后一次出队的拍号
    horizon: int                        # 实际仿真到的拍数
    reason: Optional[str] = None        # 不可行时的原因
    overflow_tick: Optional[int] = None # 首次丢帧发生的拍号
    replay: list[dict] = field(default_factory=list)


def _next_event_tick(
    t: int,
    in_flight: dict[int, int],
    signals: dict[int, str],
    arrivals: list[int],
) -> Optional[int]:
    """返回 t 之后第一个「有事发生」的拍：在途帧到达、信号到达或新帧进入上游。"""
    candidates = [k for k in in_flight.keys() if k > t]
    candidates += [k for k in signals.keys() if k > t]
    for k in range(t + 1, len(arrivals) + 1):
        if arrivals[k - 1] > 0:
            candidates.append(k)
            break
    return min(candidates) if candidates else None


def simulate(
    C: int,
    S: int,
    R: int,
    D: int,
    arrivals: list[int],
    L: int,
    H: int,
    capture: bool = True,
    max_ticks: Optional[int] = None,
    queue_capacity_override: Optional[int] = None,
    page: Optional[int] = None,
    page_size: int = PAGE_SIZE,
) -> SimResult:
    """跑一次完整仿真。

    capture=False 时不保留逐拍回放，搜索水线时用来降低开销。
    queue_capacity_override 用于「无限队列」诊断：把容量临时改大，
    测出无损所需的最小队列峰值。

    page 不为 None 时启用分页模式：仿真照常跑到实际终止拍（指标与诊断覆盖
    整轮），但只保留第 page 页（每页 page_size 拍，按拍号定页）窗口内的
    回放行；窗口之外的连续空拍直接快进到下一事件拍，不逐拍空转。
    """
    if not (0 <= L < H):
        raise ValueError("水线必须满足 0 <= 低水线 L < 高水线 H")
    cap = C if queue_capacity_override is None else queue_capacity_override
    if H > cap:
        raise ValueError("高水线 H 不能超过队列容量")
    if page is not None and page < 1:
        raise ValueError("页码 page 必须 >= 1")

    total = sum(arrivals)
    if max_ticks is None:
        # R>=1 时每拍至少出队 1 帧，这个上界足够宽松
        max_ticks = len(arrivals) + 2 * D + total + 100

    # 分页回放的拍号窗口（闭区间）
    win_lo: Optional[int] = None
    win_hi: Optional[int] = None
    if page is not None:
        win_lo = (page - 1) * page_size + 1
        win_hi = page * page_size

    q = 0                       # 交换机接收队列当前占用
    up_backlog = 0              # 上游滞留（暂停期间未发出）的帧
    up_paused = False           # 上游当前是否处于暂停态
    sw_paused = False           # 交换机侧水线状态（是否已发 PAUSE 未恢复）
    in_flight: dict[int, int] = {}   # 到达拍 -> 链路上的数据帧数
    signals: dict[int, str] = {}     # 到达拍 -> 控制信号
    dropped = 0
    peak = 0
    pause_events = 0
    last_deq_tick: Optional[int] = None
    dequeued_total = 0
    overflow_tick: Optional[int] = None
    max_link_in = 0             # 单拍到达峰值（跨整轮统计，供丢帧诊断）
    replay: list[dict] = []

    t = 1
    while t <= max_ticks:
        # 分页模式下的空档快进：仅在回放窗口之外、且整拍确定无任何事件时
        # 跳过。空拍条件：本拍无信号到达、无在途帧到达、无新帧进入上游，
        # 队列与上游滞留都已空（故本拍也不会出队或触发水线信号）。
        # R=0 不做快进，保留其稳态提前终止的逐拍语义。
        if (
            page is not None
            and not (win_lo <= t <= win_hi)
            and R >= 1
            and signals.get(t) is None
            and in_flight.get(t, 0) == 0
            and (t > len(arrivals) or arrivals[t - 1] == 0)
            and q == 0
            and up_backlog == 0
        ):
            nxt = _next_event_tick(t, in_flight, signals, arrivals)
            if nxt is None:
                t = max_ticks + 1
                break
            # 绝不能越过所查窗口的边界：窗口起点之前只跳到下一事件拍；
            # 一旦下一事件已进入/越过窗口，就落到窗口首拍，让窗口内的
            # 每一拍照常逐拍处理（含窗口内的空拍）。
            if nxt >= win_lo:
                nxt = win_lo
            # 严格前向保证：nxt 必须晚于当前拍，否则放弃快进逐拍推进
            # （正常情况下 _next_event_tick 只返回 t 之后的事件拍）。
            if nxt <= t:
                t += 1
                continue
            t = min(nxt, max_ticks + 1)
            if t > max_ticks:
                break
            continue

        # 1. 控制信号到达上游，上游切换状态
        sig = signals.pop(t, None)
        if sig is not None:
            up_paused = sig == PAUSE

        # 2. 上游发送：本拍新帧 + 历史滞留帧
        new_in = arrivals[t - 1] if t <= len(arrivals) else 0
        offered = up_backlog + new_in
        if up_paused:
            sent = 0
            up_backlog = offered
        else:
            sent = min(S, offered)
            up_backlog = offered - sent
        if sent:
            in_flight[t + D] = in_flight.get(t + D, 0) + sent

        # 3. 数据帧到达交换机，入队，装不下记丢帧
        link_in = in_flight.pop(t, 0)
        if link_in > max_link_in:
            max_link_in = link_in
        q_before_in = q
        room = cap - q
        accepted = min(link_in, room)
        drop_tick = link_in - accepted
        if drop_tick and overflow_tick is None:
            overflow_tick = t
        dropped += drop_tick
        q += accepted
        q_after_in = q
        if q > peak:  # 峰值按入队后的瞬间占用统计（丢帧也发生在这个时刻）
            peak = q

        # 4. 出队
        deq = min(R, q)
        q -= deq
        dequeued_total += deq
        if deq:
            last_deq_tick = t

        # 5. 出队后按水线发控制信号（滞回：PAUSE 后必须等到 q<=L 才 RESUME）
        emit = None
        emit_due = None
        if not sw_paused and q >= H:
            emit = PAUSE
            emit_due = t + D
            signals[emit_due] = PAUSE
            sw_paused = True
            pause_events += 1
        elif sw_paused and q <= L:
            emit = RESUME
            emit_due = t + D
            signals[emit_due] = RESUME
            sw_paused = False

        # 分页模式只捕获窗口内的回放行；非分页模式逐拍全量保留
        if capture and (page is None or win_lo <= t <= win_hi):
            replay.append(
                {
                    "tick": t,
                    "sig_in": sig or "",
                    "up_paused": up_paused,
                    "new_in": new_in,
                    "up_backlog_before": offered - new_in,
                    "up_offered": offered,
                    "up_sent": sent,
                    "up_backlog_after": up_backlog,
                    "in_flight_after": sum(in_flight.values()),
                    "link_in": link_in,
                    "q_before_in": q_before_in,
                    "dropped": drop_tick,
                    "q_after_in": q_after_in,
                    "deq": deq,
                    "q_after_deq": q,
                    "emit": emit or "",
                    "emit_due": emit_due,
                }
            )

        # 终止判定：出现丢帧即可停止（搜索场景）
        if dropped > 0:
            return SimResult(
                C, S, R, D, L, H, arrivals,
                feasible=False, dropped=dropped, peak_queue=peak,
                pause_events=pause_events, last_dequeue_tick=last_deq_tick,
                horizon=t,
                reason=_drop_reason(t, link_in, q_before_in, cap, max_link_in),
                overflow_tick=overflow_tick, replay=replay,
            )

        # 稳态提前终止（放在本拍发送登记之后，新发出的帧已进入 in_flight）：
        # 仅 R=0 需要——不再有新帧进入上游、链路与信号都已排空，剩余帧只
        # 分布在队列与上游滞留中且永远无法排空，用于无解场景快速失败。
        if (
            R == 0
            and t >= len(arrivals)
            and not in_flight
            and not signals
            and (q + up_backlog) > 0
        ):
            return SimResult(
                C, S, R, D, L, H, arrivals,
                feasible=False, dropped=dropped, peak_queue=peak,
                pause_events=pause_events, last_dequeue_tick=last_deq_tick,
                horizon=t,
                reason=(
                    f"第 {t} 拍起系统已无在途帧，但队列仍有 {q} 帧、"
                    f"上游滞留 {up_backlog} 帧，且每拍出队上限 R=0，"
                    "这些帧永远无法排空。"
                ),
                overflow_tick=overflow_tick, replay=replay,
            )

        # 全部帧无损出队，且链路 / 上游都没有残留。
        # 还要等挂起的控制信号（如最后一帧出队触发的 RESUME）投递完毕，
        # 否则回放里看不到信号到达上游，无法核对信号延迟。
        if (
            dequeued_total == total
            and q == 0
            and not in_flight
            and up_backlog == 0
            and not signals
        ):
            return SimResult(
                C, S, R, D, L, H, arrivals,
                feasible=True, dropped=0, peak_queue=peak,
                pause_events=pause_events, last_dequeue_tick=last_deq_tick,
                horizon=t, replay=replay,
            )
        t += 1

    return SimResult(
        C, S, R, D, L, H, arrivals,
        feasible=False, dropped=dropped, peak_queue=peak,
        pause_events=pause_events, last_dequeue_tick=last_deq_tick,
        horizon=max_ticks,
        reason=f"仿真 {max_ticks} 拍后队列仍未排空（出队上限 R={R}，可能为 0）",
        overflow_tick=overflow_tick, replay=replay,
    )


def _drop_reason(
    tick: int, link_in: int, q_before_in: int, cap: int, max_link_in: int
) -> str:
    if max_link_in > cap:
        return (
            f"第 {tick} 拍有 {link_in} 帧同时到达接收队列，"
            f"超过队列容量 {cap}：单拍到达峰值 {max_link_in} > 容量，"
            "PFC 无法在一帧之内腾出纳管空间，必然丢帧。"
        )
    return (
        f"第 {tick} 拍到达 {link_in} 帧时队列已占用 "
        f"{q_before_in} 帧、仅剩 {cap - q_before_in} 个空位"
        f"（容量 {cap}）：暂停信号经链路延迟到达上游之前，"
        "链路上的在途帧仍会持续到达并堆满队列。"
    )


@dataclass
class SearchResult:
    feasible: bool
    C: int
    S: int
    R: int
    D: int
    arrivals: list[int]
    # 可行时
    L: Optional[int] = None
    H: Optional[int] = None
    feasible_H: list[int] = field(default_factory=list)
    best: Optional[SimResult] = None
    # 不可行时
    reason: Optional[str] = None
    failure: Optional[SimResult] = None
    min_capacity_needed: Optional[int] = None


def find_waterlines(
    C: int, S: int, R: int, D: int, arrivals: list[int]
) -> SearchResult:
    """搜索一对能让整批帧无损出队的 (低水线 L, 高水线 H)。

    选优规则（工程上偏向保护余量最大、且 RESUME 尽早）：
      1. 固定 L=0 扫描所有 H，取能无损的最小 H（H 越小，PAUSE 越早发出，
         留给延迟链路的缓冲余量越大）；
      2. 在该 H 下取仍能无损的最大 L（L 越大，越早 RESUME，暂停代价越小）。
    """
    total = sum(arrivals)
    base_kwargs = dict(C=C, S=S, R=R, D=D, arrivals=arrivals)

    # 诊断 1：出队能力为 0，队列只进不出
    if R == 0:
        failure = simulate(L=0, H=1, capture=True, **base_kwargs)
        return SearchResult(
            feasible=False,
            reason="每拍出队上限 R=0，队列只进不出：即使 PFC 把后续帧挡在"
                   "上游，已入队的帧也永远无法排空，不存在无损出队的水线。",
            failure=failure, **base_kwargs,
        )

    # 诊断 2：用「无限队列」（容量=总帧数）测出无损所需的最小峰值
    infinite = simulate(
        L=0, H=1, capture=False,
        queue_capacity_override=total, **base_kwargs,
    )
    min_needed = infinite.peak_queue

    # 最保守水线 (L=0, H=1) 在真实容量下仍丢帧 => 任何水线都无解
    base = simulate(L=0, H=1, capture=False, **base_kwargs)
    if base.dropped > 0 or not base.feasible:
        failure = simulate(L=0, H=1, capture=True, **base_kwargs)
        if min_needed > C:
            reason = (
                f"不存在无损水线：延迟链路导致的最小无损队列峰值为 "
                f"{min_needed} 帧，而接收队列容量只有 {C} 帧。"
                "PFC 暂停信号需要在上下游之间往返生效，信号到达上游前"
                "已经在链路上的帧无法撤回，会继续到达并堆满队列。"
            )
        else:
            reason = failure.reason or "最保守水线 (L=0, H=1) 下仍出现丢帧。"
        return SearchResult(
            feasible=False, reason=reason, failure=failure,
            min_capacity_needed=min_needed, **base_kwargs,
        )

    # 扫描可行高水线（L=0 是最容易无损的低水线）
    feasible_H: list[int] = []
    for H in range(1, C + 1):
        r = simulate(L=0, H=H, capture=False, **base_kwargs)
        if r.feasible:
            feasible_H.append(H)

    H_star = min(feasible_H)

    # 在 H_star 下取最大的可行 L（可行 L 从 0 起连续）
    L_star = 0
    for L in range(1, H_star):
        r = simulate(L=L, H=H_star, capture=False, **base_kwargs)
        if r.feasible:
            L_star = L

    best = simulate(L=L_star, H=H_star, capture=True, **base_kwargs)
    return SearchResult(
        feasible=True, L=L_star, H=H_star,
        feasible_H=feasible_H, best=best,
        min_capacity_needed=min_needed, **base_kwargs,
    )
