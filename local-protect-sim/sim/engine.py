"""模拟引擎：事件应用、优先级准入控制、分阶段 IGP 收敛、临时转发环检测。

时间模型（每个拓扑事件内部）：
  t0   链路状态改变，PLR 立即做本地保护倒换 / 流切回（远快于 IGP），
       保护池按优先级重算准入；此刻 FIB 尚未收敛 —— 临时环的主要窗口。
  收敛 各节点按事件给定的顺序逐个更新 FIB，每更新一个节点做一次全网环检测。
  稳态 收敛完成。
"""
from __future__ import annotations

from .model import (Alarm, Event, Flow, FlowState, PhaseSnap, StepReport,
                    Topology, Trace)
from .routing import compute_fib

DETOUR_EXPLICIT = "explicit"      # detour 以隧道/显式路径实现（防环）
DETOUR_HOP_BY_HOP = "hop-by-hop"  # detour 只钉第一跳，之后逐跳查 FIB（可能成环）


class Engine:
    def __init__(self, topo: Topology, flows: list[Flow], dst: str,
                 pool_links: set[tuple[str, str]], pool_capacity: int,
                 detour_mode: str = DETOUR_EXPLICIT):
        self.topo = topo
        self.flows = flows
        self.dst = dst
        self.pool_links = pool_links      # 共享备用链路集合（共用一个保护池）
        self.pool_capacity = pool_capacity
        self.detour_mode = detour_mode
        self.fib = compute_fib(topo, dst)

    # ------------------------------------------------------------------ 事件

    def apply(self, ev: Event) -> StepReport:
        rep = StepReport(event=ev.describe(), pool_cap=self.pool_capacity)
        # 物理链路故障/恢复：两个方向一起改变
        targets = [self.topo.link(*ev.link),
                   self.topo.link(ev.link[1], ev.link[0])]
        targets = [l for l in targets if l is not None]
        assert targets, f"未知链路 {ev.link}"
        for l in targets:
            l.up = (ev.kind == "recover")
        if ev.kind == "fail":
            self._on_link_down(ev, rep)
        else:
            self._on_link_up(ev, rep)
        rep.pool_used = self._pool_used()

        # t0：倒换/切回已完成，FIB 尚未收敛 —— 临时环窗口
        self._snapshot(rep, "t0 保护倒换窗口（FIB 未收敛）")

        # IGP 分阶段收敛：按事件给定顺序逐节点更新 FIB，每步检测环
        old_fib = self.fib
        new_fib = compute_fib(self.topo, self.dst)
        changed = [n for n in new_fib if new_fib[n] != old_fib.get(n)]
        order = ([n for n in ev.fib_order if n in changed]
                 + [n for n in changed if n not in ev.fib_order])
        self.fib = dict(old_fib)
        for i, node in enumerate(order, 1):
            self.fib[node] = new_fib[node]
            self._snapshot(
                rep, f"收敛 {i}/{len(order)}：节点 {node} 更新 FIB "
                     f"(下一跳 {old_fib.get(node)} → {new_fib[node]})")
        self.fib = new_fib
        self._snapshot(rep, "稳态")
        return rep

    def _on_link_down(self, ev: Event, rep: StepReport) -> None:
        # detour 恰好经过故障物理链路的已保护流：工作与保护路径同时不可用 → DOWN
        physical = {ev.link, (ev.link[1], ev.link[0])}
        for f in self.flows:
            if f.state == FlowState.PROTECTED and f.detour \
                    and physical & set(_segments(f.detour)):
                f.state = FlowState.DOWN
                rep.transitions.append(f"{f.name}: PROTECTED → DOWN（detour 经过故障链路）")
                rep.alarms.append(Alarm("DOWN", f.name, "工作路径与 detour 均不可用"))
        self._recompute_admission(rep)

    def _on_link_up(self, ev: Event, rep: StepReport) -> None:
        # revertive：工作路径恢复的流切回（释放保护池）。
        # 注意：恢复顺序与故障顺序可能相反，这里只按"工作路径是否恢复"判定，
        # 与故障发生的先后无关。
        for f in self.flows:
            if f.is_lsp and f.state in (FlowState.PROTECTED, FlowState.PREEMPTED,
                                        FlowState.DOWN) and self._working_path_ok(f):
                old = f.state
                f.state = FlowState.WORKING
                rep.transitions.append(f"{f.name}: {old.value} → WORKING（工作路径恢复，切回）")
                rep.alarms.append(Alarm("RESTORED", f.name,
                                        f"工作路径恢复，流切回，释放保护池；通知头端 {f.src}"))
        self._recompute_admission(rep)   # 池子可能腾出，等待中的流补位

    # ------------------------------------------------------------------ 准入

    def _needs_protection(self, f: Flow) -> bool:
        return (f.is_lsp and f.protected_link is not None
                and not self.topo.link(*f.protected_link).up
                and f.state != FlowState.DOWN)

    def _recompute_admission(self, rep: StepReport) -> None:
        """保护池准入控制：候选流按 (优先级降, 带宽升, 名字) 排序贪心装入，
        装不下的挤出为 PREEMPTED 并上报告警。幂等，可反复重算。"""
        cands = [f for f in self.flows if self._needs_protection(f)]
        cands.sort(key=lambda f: (-f.priority, f.bandwidth, f.name))
        used, admitted = 0, set()
        for f in cands:
            if used + f.bandwidth <= self.pool_capacity:
                admitted.add(f.name)
                used += f.bandwidth
        for f in cands:
            if f.name in admitted:
                if f.state == FlowState.WORKING:
                    f.state = FlowState.PROTECTED
                    rep.transitions.append(
                        f"{f.name}: WORKING → PROTECTED（倒换到 detour "
                        f"{'→'.join(f.detour)}，占池 {f.bandwidth}）")
                elif f.state == FlowState.PREEMPTED:
                    f.state = FlowState.PROTECTED
                    rep.transitions.append(f"{f.name}: PREEMPTED → PROTECTED（池腾出，补位）")
                    rep.alarms.append(Alarm("READMITTED", f.name,
                                            f"保护池腾出，重新获得保护；通知头端 {f.src}"))
            else:
                if f.state in (FlowState.WORKING, FlowState.PROTECTED):
                    old = f.state
                    f.state = FlowState.PREEMPTED
                    holders = [g.name for g in cands if g.name in admitted]
                    rep.transitions.append(f"{f.name}: {old.value} → PREEMPTED（被挤出）")
                    rep.alarms.append(Alarm(
                        "PREEMPTED", f.name,
                        f"保护池容量不足（{used}/{self.pool_capacity} 已被 "
                        f"{holders} 占用，本流需 {f.bandwidth}，优先级 {f.priority}）："
                        f"保护不可用，降级 best-effort 逐跳转发，"
                        f"并向头端 {f.src} 上报 PROTECTION-PREEMPTED 告警"))

    def _pool_used(self) -> int:
        return sum(f.bandwidth for f in self.flows if f.state == FlowState.PROTECTED)

    def _working_path_ok(self, f: Flow) -> bool:
        return all(self.topo.link(s, d) is not None and self.topo.link(s, d).up
                   for s, d in _segments(f.working_path))

    # ------------------------------------------------------------------ 转发轨迹

    def trace(self, f: Flow) -> Trace:
        """计算一条流当前实际的逐跳转发路径，检测环 / 黑洞。"""
        if f.state == FlowState.DOWN:
            return Trace(f.name, [f.src], problem="DOWN", note="工作与保护路径均不可用")
        if not f.is_lsp:                       # best-effort：全程按 FIB
            return self._fib_trace(f, [f.src])
        if f.state == FlowState.WORKING:       # 显式工作路径
            return self._explicit_trace(f, list(f.working_path))
        if f.state == FlowState.PROTECTED:
            plr, mp = f.detour[0], f.detour[-1]
            head = f.working_path[:f.working_path.index(plr) + 1]   # src…PLR
            if self.detour_mode == DETOUR_EXPLICIT:
                # 隧道化 detour：严格沿显式路径到 MP，再接工作路径尾部，不查 FIB
                rest = f.working_path[f.working_path.index(mp) + 1:]
                return self._explicit_trace(f, head + f.detour[1:] + rest)
            # hop-by-hop：PLR 把流量钉到 detour 第二跳，之后逐跳查 FIB
            return self._fib_trace(f, head + [f.detour[1]])
        # PREEMPTED：降级 best-effort，全程按 FIB
        return self._fib_trace(f, [f.src])

    def _explicit_trace(self, f: Flow, path: list[str]) -> Trace:
        for s, d in _segments(path):
            link = self.topo.link(s, d)
            if link is None or not link.up:
                return Trace(f.name, path, problem="BLACKHOLE",
                             note=f"显式路径经过已断链路 {s}→{d}")
        return Trace(f.name, path)

    def _fib_trace(self, f: Flow, path: list[str]) -> Trace:
        seen = {n: i for i, n in enumerate(path)}
        cur = path[-1]
        for _ in range(2 * len(self.topo.nodes) + 4):
            if cur == f.dst:
                return Trace(f.name, path)
            nh = self.fib.get(cur)
            if nh is None:
                return Trace(f.name, path, problem="BLACKHOLE",
                             note=f"节点 {cur} 无到 {f.dst} 的路由")
            link = self.topo.link(cur, nh)
            if link is None or not link.up:
                return Trace(f.name, path + [nh], problem="BLACKHOLE",
                             note=f"节点 {cur} 的旧 FIB 指向已断链路 {cur}→{nh}")
            if nh in seen:                    # 回到已访问节点 → 转发环
                cycle = path[seen[nh]:] + [nh]
                return Trace(f.name, path + [nh], problem="LOOP", cycle=cycle,
                             note=f"临时转发环 {'→'.join(cycle)}")
            path = path + [nh]
            seen[nh] = len(path) - 1
            cur = nh
        return Trace(f.name, path, problem="LOOP", cycle=path, note="超过跳数上限")

    # ------------------------------------------------------------------ 快照

    def _snapshot(self, rep: StepReport, phase: str) -> None:
        rep.phases.append(PhaseSnap(phase, [self.trace(f) for f in self.flows]))


def _segments(path: list[str]) -> list[tuple[str, str]]:
    return list(zip(path, path[1:]))
