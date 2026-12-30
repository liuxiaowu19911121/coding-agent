#!/usr/bin/env python3
"""LangGraph PoC：仅对比 DAG 编排层，不替换主状态机。

- 可选依赖 langgraph；未安装则跳过
- 用 mock executor 跑 st1 -> st2 串行图，与 tools/dag.py 的 topo_sort 语义对照
- 输出结论：主项目保留自研 DAG + 状态机，LangGraph 仅作上层 DSL/可视化候选
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _run_self_developed():
    from tools.dag import topo_sort, validate_dag

    dag = {
        "subtasks": [
            {"id": "st1", "description": "d1", "depends_on": [],
             "target_files": ["src/a.py"], "acceptance": "ok"},
            {"id": "st2", "description": "d2", "depends_on": ["st1"],
             "target_files": ["src/b.py"], "acceptance": "ok"},
        ],
        "parent_acceptance": "ok",
        "reasoning": "poc",
    }
    ok, reason = validate_dag(dag)
    if not ok:
        return None, f"validate failed: {reason}"
    order = topo_sort(dag)
    return order, ""


def _run_langgraph():
    try:
        from typing import TypedDict
        from langgraph.graph import StateGraph, END
    except Exception as e:
        return None, f"langgraph not available: {e}"

    class S(TypedDict):
        results: dict
        order: list

    def st1(state: S):
        return {"results": {**state.get("results", {}), "st1": "SUCCESS"},
                "order": state.get("order", []) + ["st1"]}

    def st2(state: S):
        return {"results": {**state.get("results", {}), "st2": "SUCCESS"},
                "order": state.get("order", []) + ["st2"]}

    g = StateGraph(S)
    g.add_node("st1", st1)
    g.add_node("st2", st2)
    g.set_entry_point("st1")
    g.add_edge("st1", "st2")
    g.add_edge("st2", END)
    app = g.compile()
    out = app.invoke({"results": {}, "order": []})
    return out.get("order"), ""


def main() -> int:
    self_order, self_err = _run_self_developed()
    lg_order, lg_err = _run_langgraph()

    print("== Self-developed tools/dag.py ==")
    print("order:", self_order, "| err:", self_err)
    print("\n== LangGraph StateGraph PoC ==")
    print("order:", lg_order, "| err:", lg_err)

    if self_order is None:
        return 1

    print("\n== Conclusion ==")
    print("- DAG 编排层自研（validate/topo/conflict/budget）已覆盖需求，零额外依赖。")
    print("- LangGraph 可作为上层 DSL/可视化候选，但锁/CAS/沙箱/预算/审计仍需控制面自研。")
    print("- 主路径不引入 langgraph；PoC 仅用于面试对比。")
    return 0


if __name__ == "__main__":
    sys.exit(main())