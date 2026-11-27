"""数据模型：拓扑、链路、流、事件、告警、转发轨迹。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class FlowState(Enum):
    WORKING = "WORKING"        # 走在工作路径上
    PROTECTED = "PROTECTED"    # 已倒换到 detour，占用共享保护池
    PREEMPTED = "PREEMPTED"    # 保护池不足被挤出，降级为 best-effort（无保护）
    DOWN = "DOWN"              # 工作路径与 detour 均不可用


@dataclass
class Link:
    src: str
    dst: str
    cost: int
    up: bool = True

    @property
    def key(self) -> tuple[str, str]:
        return (self.src, self.dst)


@dataclass
class Flow:
    name: str
    src: str
    dst: str
    priority: int = 0                       # 数值越大优先级越高；0 = best-effort
    bandwidth: int = 0
    working_path: list[str] | None = None   # None → 纯 best-effort，逐跳按 FIB 转发
    protected_link: tuple[str, str] | None = None  # 本流受保护的工作链路
    detour: list[str] | None = None         # 本地保护显式路径 PLR→…→MP
    state: FlowState = FlowState.WORKING

    @property
    def is_lsp(self) -> bool:
        return self.working_path is not None


@dataclass
class Topology:
    links: dict[tuple[str, str], Link]

    @property
    def nodes(self) -> list[str]:
        ns: list[str] = []
        for s, d in self.links:
            if s not in ns:
                ns.append(s)
            if d not in ns:
                ns.append(d)
        return ns

    def link(self, s: str, d: str) -> Link | None:
        return self.links.get((s, d))


@dataclass
class Event:
    """拓扑事件：链路故障或恢复。fib_order 指定 IGP 收敛时各节点更新 FIB 的顺序。"""
    kind: str                      # "fail" | "recover"
    link: tuple[str, str]
    fib_order: list[str] = field(default_factory=list)

    def describe(self) -> str:
        verb = "故障" if self.kind == "fail" else "恢复"
        return f"{verb} 链路 {self.link[0]}—{self.link[1]}"


@dataclass
class Alarm:
    """被挤出 / 补位 / 恢复等需要上报的事件（类比 trap / PathErr / 头端通知）。"""
    kind: str      # PREEMPTED | READMITTED | RESTORED | DOWN
    flow: str
    detail: str


@dataclass
class Trace:
    """一条流在当前状态下逐跳转发的结果。"""
    flow: str
    path: list[str]
    problem: str | None = None        # None | "LOOP" | "BLACKHOLE" | "DOWN"
    cycle: list[str] | None = None    # problem == "LOOP" 时的环节点序列
    note: str = ""


@dataclass
class PhaseSnap:
    """某一阶段（倒换窗口 / 某个收敛批次 / 稳态）全部流的转发快照。"""
    phase: str
    traces: list[Trace]


@dataclass
class StepReport:
    """一个事件从发生到收敛完成的完整报告。"""
    event: str
    transitions: list[str] = field(default_factory=list)  # 流状态迁移
    alarms: list[Alarm] = field(default_factory=list)     # 本步产生的告警
    phases: list[PhaseSnap] = field(default_factory=list)
    pool_used: int = 0
    pool_cap: int = 0
