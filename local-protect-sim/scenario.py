"""具体场景：多条 LSP 共用一段备用链路，双故障相继发生，恢复顺序相反。

拓扑（有向链路，标注 IGP cost）：

                    A ──1──► B
                   ▲│        │
                 1/ │1       │1
                 /  ▼        ▼
        S ──1──►    C ──5──► F ──1──► E ──1──► D
                   ▲         ▲        ▲
                   │1        │1       │10
                   A ──1──► G ────────┘

  （A→C、C→F、F→E 为共享备用链路，构成容量 40 的保护池）

流：
  F0  best-effort  S→D，无保护，全程按 FIB（用于暴露 IGP 微环）
  F1  LSP  优先级100 带宽30  工作 S→A→B→E→D  保护链路 A→B  detour A→C→F→E
  F2  LSP  优先级50  带宽30  工作 S→A→G→E→D  保护链路 A→G  detour A→C→F→E（与 F1 共用）

关键点：C 到 D 的 IGP 最优路径原本是 C→A→B→E→D（cost 4 < 经 F 的 7），
所以 A→B 故障后若 C 尚未收敛，A 倒换到 C 的流量会被 C 指回 A —— 临时环 A↔C。

事件序列（恢复顺序与发生顺序相反）：
  E1 fail    A→B      F1 单故障，池 30/40 够用
  E2 fail    A→G      双故障，需 60 > 40，按优先级挤出 F2
  E3 recover A→G      后发生的先恢复：F2 切回工作路径
  E4 recover A→B      F1 切回，池清空
"""
from __future__ import annotations

from sim.engine import DETOUR_EXPLICIT, DETOUR_HOP_BY_HOP, Engine
from sim.model import Event, Flow, Link, Topology

DST = "D"
POOL_LINKS = {("A", "C"), ("C", "F"), ("F", "E")}
POOL_CAPACITY = 40


def build_engine(detour_mode: str) -> Engine:
    links = {}
    # 物理链路（双向同 cost），故障时双向一起断
    physical = [("S", "A", 1),
                ("A", "B", 1), ("B", "E", 1),
                ("A", "C", 1), ("C", "F", 5), ("F", "E", 1),
                ("A", "G", 1), ("G", "E", 10),
                ("E", "D", 1)]
    for s, d, c in physical:
        links[(s, d)] = Link(s, d, c)
        links[(d, s)] = Link(d, s, c)
    flows = [
        Flow("F0", "S", DST),                                   # best-effort
        Flow("F1", "S", DST, priority=100, bandwidth=30,
             working_path=["S", "A", "B", "E", "D"],
             protected_link=("A", "B"), detour=["A", "C", "F", "E"]),
        Flow("F2", "S", DST, priority=50, bandwidth=30,
             working_path=["S", "A", "G", "E", "D"],
             protected_link=("A", "G"), detour=["A", "C", "F", "E"]),
    ]
    return Engine(Topology(links), flows, DST, POOL_LINKS, POOL_CAPACITY,
                  detour_mode=detour_mode)


def events_lifo_recovery(safe_fib_order: bool) -> list[Event]:
    """故障 A→B、A→G 相继发生，恢复顺序相反（先 A→G 后 A→B）。

    safe_fib_order=True 时每事件给出无环的 FIB 更新顺序；
    False 时故意给出会成环的顺序，用于演示哪些临时环必须被阻止。
    """
    # A→B 故障后需更新 FIB 的节点是 {A, C}：安全顺序是先 C 后 A
    e1_order = ["C", "A"] if safe_fib_order else ["A", "C"]
    # A→B 恢复后需更新的也是 {A, C}：安全顺序相反，先 A 后 C
    e4_order = ["A", "C"] if safe_fib_order else ["C", "A"]
    return [
        Event("fail", ("A", "B"), fib_order=e1_order),
        Event("fail", ("A", "G")),
        Event("recover", ("A", "G")),     # 恢复顺序与发生顺序相反
        Event("recover", ("A", "B"), fib_order=e4_order),
    ]


def events_fifo_recovery() -> list[Event]:
    """对照组：恢复顺序与发生顺序相同（先 A→B 后 A→G）。"""
    return [
        Event("fail", ("A", "B"), fib_order=["C", "A"]),
        Event("fail", ("A", "G")),
        Event("recover", ("A", "B"), fib_order=["A", "C"]),   # 先发生的先恢复
        Event("recover", ("A", "G")),
    ]
