"""IGP 路由计算：由当前 up 的链路算所有节点到目的地的最短路径下一跳（FIB）。"""
from __future__ import annotations

import heapq

from .model import Topology


def compute_fib(topo: Topology, dst: str) -> dict[str, str | None]:
    """返回 {节点: 到 dst 的下一跳}。不可达 / 目的地自身 → None。

    在反向图上从 dst 跑 Dijkstra，反向路径上的前驱即正向下一跳。
    """
    radj: dict[str, list[tuple[str, int]]] = {}
    for (s, d), link in topo.links.items():
        if link.up:
            radj.setdefault(d, []).append((s, link.cost))

    dist: dict[str, float] = {dst: 0}
    nexthop: dict[str, str | None] = {n: None for n in topo.nodes}
    pq: list[tuple[float, str]] = [(0, dst)]
    while pq:
        du, u = heapq.heappop(pq)
        if du > dist.get(u, float("inf")):
            continue
        for v, c in radj.get(u, []):   # 正向链路 v→u
            nd = du + c
            if nd < dist.get(v, float("inf")):
                dist[v] = nd
                nexthop[v] = u         # v 到 dst 的下一跳是 u
                heapq.heappush(pq, (nd, v))
    return nexthop
