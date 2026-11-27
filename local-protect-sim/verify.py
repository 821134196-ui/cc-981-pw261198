"""逐步验证：运行场景并逐步断言 + 打印报告。

三组运行：
  1. unsafe  hop-by-hop detour + 不安全 FIB 更新顺序 → 演示会出现哪些临时环
  2. safe    隧道化 detour + 有序 FIB 更新          → 验证这些环都被阻止
  3. fifo    对照：恢复顺序与故障顺序相同时，被挤出的流如何补位
"""
from __future__ import annotations

import sys

from sim.engine import DETOUR_EXPLICIT, DETOUR_HOP_BY_HOP
from sim.model import FlowState, StepReport, Trace
from scenario import (DST, POOL_CAPACITY, build_engine, events_fifo_recovery,
                      events_lifo_recovery)

PASS = 0


def check(cond: bool, msg: str) -> None:
    global PASS
    if not cond:
        raise AssertionError(f"验证失败: {msg}")
    PASS += 1
    print(f"    ✔ {msg}")


def fmt_trace(t: Trace) -> str:
    p = "→".join(t.path)
    if t.problem == "LOOP":
        return f"{t.flow}: {p}  ⛔ {t.note} —— 必须阻止"
    if t.problem == "BLACKHOLE":
        return f"{t.flow}: {p}  ✂ 黑洞（{t.note}）"
    if t.problem == "DOWN":
        return f"{t.flow}: ✗ DOWN（{t.note}）"
    return f"{t.flow}: {p} ✓"


def print_step(i: int, n: int, rep: StepReport) -> None:
    print(f"\n{'=' * 64}\n步骤 {i}/{n}: {rep.event}\n{'-' * 64}")
    for tr in rep.transitions:
        print(f"  [倒换] {tr}")
    print(f"  [保护池] {rep.pool_used}/{rep.pool_cap}")
    for al in rep.alarms:
        print(f"  [告警 {al.kind}] {al.flow}: {al.detail}")
    for ph in rep.phases:
        print(f"  [{ph.phase}]")
        for t in ph.traces:
            print(f"      {fmt_trace(t)}")


def loops_of(rep: StepReport) -> list[tuple[str, str, frozenset]]:
    """(阶段, 流, 环节点集合) 列表。"""
    out = []
    for ph in rep.phases:
        for t in ph.traces:
            if t.problem == "LOOP":
                out.append((ph.phase, t.flow, frozenset(t.cycle)))
    return out


def blackholes_of(rep: StepReport) -> list[tuple[str, str]]:
    return [(ph.phase, t.flow) for ph in rep.phases for t in ph.traces
            if t.problem == "BLACKHOLE"]


def final_states(engine) -> dict[str, FlowState]:
    return {f.name: f.state for f in engine.flows}


def run(events, detour_mode, verbose=True) -> tuple[list[StepReport], object]:
    engine = build_engine(detour_mode)
    # 初始稳态
    init = {f.name: "→".join(engine.trace(f).path) for f in engine.flows}
    if verbose:
        print(f"\n初始稳态（detour 模式: {detour_mode}）: "
              + ", ".join(f"{k}={v}" for k, v in init.items()))
    reports = []
    for i, ev in enumerate(events, 1):
        rep = engine.apply(ev)
        reports.append(rep)
        if verbose:
            print_step(i, len(events), rep)
    return reports, engine


# ---------------------------------------------------------------- 运行 1：unsafe

def run_unsafe() -> None:
    print("\n" + "#" * 64)
    print("# 运行 1 [unsafe] hop-by-hop detour + 不安全 FIB 更新顺序")
    print("# 目的：暴露重路由过程中会出现的临时转发环")
    print("#" * 64)
    reports, engine = run(events_lifo_recovery(safe_fib_order=False),
                          DETOUR_HOP_BY_HOP)
    e1, e2, e3, e4 = reports

    print("\n  -- 断言：临时环出现在预期的位置 --")
    e1_loops = loops_of(e1)
    check(any(ph.startswith("t0") and f == "F1" and c == {"A", "C"}
              for ph, f, c in e1_loops),
          "E1 t0 倒换窗口：F1 在 detour 上形成临时环 A↔C（PLR 倒换快于 IGP 收敛）")
    check(any("收敛 1/" in ph and c == {"A", "C"} for ph, _, c in e1_loops),
          "E1 收敛（A 先更新）：F0/F1 形成临时环 A↔C")
    check(loops_of(e2) == [] and loops_of(e3) == [],
          "E2/E3 仅 stub 节点 G 的 FIB 变化，不产生环")
    check(any("收敛 1/" in ph and c == {"A", "C"} for ph, _, c in loops_of(e4)),
          "E4 恢复收敛（C 先更新）：F0 形成临时环 A↔C —— 恢复方向同样有成环窗口")
    check(any(f == "F0" for _, f in blackholes_of(e1)),
          "E1 收敛前 F0 旧 FIB 指向已断链路 A→B，出现黑洞丢包")

    n_loops = sum(len(loops_of(r)) for r in reports)
    print(f"\n  结论：共检出 {n_loops} 处临时环（环节点均为 A↔C），"
          "必须阻止 —— 手段见运行 2")


# ---------------------------------------------------------------- 运行 2：safe

def run_safe() -> None:
    print("\n" + "#" * 64)
    print("# 运行 2 [safe] 隧道化 detour(explicit) + 有序 FIB 更新")
    print("# 目的：验证防环手段有效，并逐步验证优先级选择与挤出报告")
    print("#" * 64)
    reports, engine = run(events_lifo_recovery(safe_fib_order=True),
                          DETOUR_EXPLICIT)
    e1, e2, e3, e4 = reports

    print("\n  -- 断言：全程无临时环 --")
    for i, rep in enumerate(reports, 1):
        check(loops_of(rep) == [], f"步骤 {i}（{rep.event}）全程无转发环")

    print("\n  -- 断言：单故障时容量够，高优先级流可转发 --")
    # E1 后：F1 PROTECTED 且路径可达
    t_f1 = last_trace(e1, "F1")
    check(t_f1.problem is None and t_f1.path == ["S", "A", "C", "F", "E", "D"],
          "E1 后 F1 经 detour A→C→F→E 正常转发（池 30/40）")
    check(e1.pool_used == 30, "E1 后保护池占用 30/40")

    print("\n  -- 断言：双故障相继，按优先级选择，被挤出流有报告 --")
    t_f1 = last_trace(e2, "F1")
    t_f2 = last_trace(e2, "F2")
    check(t_f1.problem is None and t_f1.path == ["S", "A", "C", "F", "E", "D"],
          "E2 后高优先级 F1 仍受保护、正常转发")
    check(t_f2.problem is None and t_f2.path == ["S", "A", "C", "F", "E", "D"],
          "E2 后 F2 被挤出，降级 best-effort 仍可达（无保护、无带宽保证）")
    pre = [a for a in e2.alarms if a.kind == "PREEMPTED" and a.flow == "F2"]
    check(len(pre) == 1 and "头端 S" in pre[0].detail and "F1" in pre[0].detail,
          "E2 产生 PREEMPTED 告警：说明占用者、原因，并通知头端 S")
    check(e2.pool_used == 30, "E2 后池仍 30/40（F2 未挤入）")

    print("\n  -- 断言：恢复顺序与发生顺序相反时状态正确 --")
    check(any(a.kind == "RESTORED" and a.flow == "F2" for a in e3.alarms),
          "E3（后发生的 A→G 先恢复）：F2 切回工作路径并上报 RESTORED")
    t_f1 = last_trace(e3, "F1")
    check(t_f1.problem is None and t_f1.path == ["S", "A", "C", "F", "E", "D"],
          "E3 后 F1 仍在 detour 上（A→B 未恢复，保护保持）")
    check(e3.pool_used == 30, "E3 后池占用不变（F2 切回不经过池）")
    check(any(a.kind == "RESTORED" and a.flow == "F1" for a in e4.alarms),
          "E4（A→B 最后恢复）：F1 切回工作路径")
    check(e4.pool_used == 0, "E4 后保护池清空")
    t_f1, t_f2 = last_trace(e4, "F1"), last_trace(e4, "F2")
    check(t_f1.path == ["S", "A", "B", "E", "D"] and t_f2.path == ["S", "A", "G", "E", "D"],
          "E4 后 F1/F2 均回到各自工作路径")


def last_trace(rep: StepReport, flow: str) -> Trace:
    return next(t for t in rep.phases[-1].traces if t.flow == flow)


# ---------------------------------------------------------------- 运行 3：fifo 对照

def run_fifo() -> None:
    print("\n" + "#" * 64)
    print("# 运行 3 [对照] 恢复顺序与故障顺序相同（先 A→B 后 A→G）")
    print("# 目的：对比恢复顺序对被挤出流命运的影响")
    print("#" * 64)
    reports, engine = run(events_fifo_recovery(), DETOUR_EXPLICIT)
    e1, e2, e3, e4 = reports

    print("\n  -- 断言：先恢复 A→B 时，被挤出的 F2 补位重新获得保护 --")
    check(any(a.kind == "READMITTED" and a.flow == "F2" for a in e3.alarms),
          "E3（A→B 先恢复）：F1 切回释放池，F2 补位 PROTECTED 并上报 READMITTED")
    t_f2 = last_trace(e3, "F2")
    check(t_f2.problem is None and t_f2.path == ["S", "A", "C", "F", "E", "D"],
          "E3 后 F2 经 detour 受保护转发")
    check(any(a.kind == "RESTORED" and a.flow == "F2" for a in e4.alarms),
          "E4（A→G 恢复）：F2 最终切回工作路径")
    for i, rep in enumerate(reports, 1):
        check(loops_of(rep) == [], f"对照组步骤 {i} 无转发环")


def main() -> None:
    run_unsafe()
    run_safe()
    run_fifo()
    print("\n" + "=" * 64)
    print(f"全部验证通过（{PASS} 项断言）。")


if __name__ == "__main__":
    main()
