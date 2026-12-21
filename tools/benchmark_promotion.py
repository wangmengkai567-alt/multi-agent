"""Replay the five-expert promotion benchmark with isolated offline providers."""

import argparse
import asyncio
import io
import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from openpyxl import Workbook
from pytest import MonkeyPatch

from agent.reflection import tool_evidence
from agent.runtime import workers
from agent.runtime.checkpoints import write_json
from agent.runtime.context import get_run_context
from agent.runtime.hooks import active_call
from tools.verify_project import ROOT, write_text
from utils.secure_paths import confined_path

QUESTION = "综合活动表、订单与公开资料复盘活动，算出变化并核对因果证据。"
ANSWER = "# 活动复盘\n\n活动订单总额为 120，对照期为 100，相对增长 20%。现有证据不足以判断促销因果。"
PHASES = {
    "queue": "运行排队",
    "planning": "主助手协调与计划登记",
    "collection": "取证、计算与核验",
    "report": "生成报告",
    "delivery": "记录与交付",
}


def work_item(key, goal, kind, dependencies, expert=None):
    return dict(
        item_id=key,
        status="pending",
        goal=goal,
        user_requirement=goal,
        dependencies=dependencies,
        completion_conditions=[dict(description=goal, evidence_kind=kind)],
        expert=expert,
    )


PLAN = [
    work_item("promo", "读取活动对照表和金额", "document", [], "document"),
    work_item("market", "查找行业基准", "web", [], "search"),
    work_item("orders", "查询活动订单总额", "sql", ["promo"], "db"),
    work_item("compare", "计算活动与对照期订单总额的相对变化", "calculation", ["promo", "orders"], "analysis"),
    work_item("audit", "判断促销导致增长的证据是否充分", "record", ["promo", "market", "orders", "compare"], "review"),
    work_item("report", "交付报告", "delivery", ["audit"]),
]


def workbook_bytes():
    workbook = Workbook()
    workbook.active.append(["period", "total"])
    workbook.active.append(["prior", 100])
    workbook.active.append(["other", 35])
    stream = io.BytesIO()
    workbook.save(stream)
    workbook.close()
    return stream.getvalue()


def source_ref(context, item_id, position=0):
    (task_id,) = context.required_work[item_id]["task_ids"]
    (record,) = [row for row in context.task_results[task_id]["evidence"] if row["sources"]]
    return dict(task_id=task_id, call_id=record["call_id"], source_key=record["sources"][position]["key"])


def benchmark_model(scripted_model, call):
    class PromotionExpert(scripted_model):
        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            context = get_run_context()
            target = active_call.get().actor
            records = tool_evidence.get() or []
            if records:
                sources = [source for record in records for source in record["sources"]]
                if not sources:
                    raise RuntimeError(f"{target} did not obtain evidence")
                result = {
                    "document": "对照表含 prior 期金额 100。",
                    "search": "样例行业资料按门店分组，口径与单次活动不同。",
                    "db": "只读查询返回三笔订单的总额 120。",
                    "analysis": "按 (120 − 100) ÷ 100 得到相对增长 20%。",
                    "review": "缺少控制同期因素的对照，促销原因证据不足。",
                }[target]
                response = AIMessage(
                    content=json.dumps(
                        dict(
                            result=result, completion_basis=[dict(condition_index=0, result=result, source_indexes=[0])]
                        ),
                        ensure_ascii=False,
                    )
                )
            elif target == "document":
                response = call("read_document", {"filename": "uploads/promo.xlsx"}, "promo")
            elif target == "search":
                response = call("internet_search", {"query": "retail promotion benchmark"}, "benchmark")
            elif target == "db":
                response = call(
                    "execute_sql_query",
                    {"query": "SELECT COUNT(*) AS orders, SUM(total) AS total FROM orders"},
                    "orders",
                )
            elif target == "analysis":
                response = call(
                    "calculate_metric",
                    dict(
                        operation="relative_change",
                        first=dict(source=source_ref(context, "orders"), function="sum", column="total"),
                        second=dict(
                            source=source_ref(context, "promo", position=1),
                            function="sum",
                            column="total",
                            header_row=1,
                            filters={"period": "prior"},
                        ),
                    ),
                    "compare",
                )
            elif target == "review":
                response = call(
                    "record_evidence_review",
                    dict(
                        findings=[
                            dict(
                                claim="促销导致增长",
                                verdict="证据不足",
                                reason="缺少可以区分促销与同期因素的对照数据。",
                                sources=[source_ref(context, "compare"), source_ref(context, "market")],
                            )
                        ]
                    ),
                    "review",
                )
            else:
                raise RuntimeError(f"Unexpected expert: {target}")
            return ChatResult(generations=[ChatGeneration(message=response)])

    return PromotionExpert(responses=[])


def setup_providers(patch):
    original = workers.run_operation

    def operation(name, payload, *, seconds, on_event=None):
        if name == "database":
            if payload["action"] != "select":
                raise RuntimeError("Unexpected database operation")
            return "orders,total\n3,120\n"
        if name == "tavily":
            on_event({"event": "progress", "kind": "transport"})
            return dict(
                results=[
                    dict(
                        url="https://example.test/promotion-benchmark",
                        title="样例行业基准",
                        content="合成行业资料按门店汇总销售，各门店活动期与对照期定义不同。",
                    )
                ]
            )
        return original(name, payload, seconds=seconds, on_event=on_event)

    patch.setattr(workers, "run_operation", operation)
    patch.setenv("TAVILY_API_KEY", "offline-fixture")
    patch.setenv("MYSQL_READONLY_USER", "fixture_reader")
    patch.setenv("MYSQL_READONLY_PASSWORD", "fixture-only")
    patch.setenv("MYSQL_DATABASE", "fixture_database")


def observe_persistence(patch):
    from agent.runtime import checkpoints
    from agent.runtime.events import EventSink

    samples = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    original_flush = EventSink.flush
    original_write = checkpoints.write_state_json

    def record(kind, started):
        context = get_run_context()
        if context is not None:
            call = active_call.get()
            owner = call.task_id if call and call.task_id else "main"
            elapsed = (perf_counter() - started) * 1000
            samples[context.run_id][owner][kind] += elapsed
            if kind == "event_flush_ms" and owner != "main" and context.task_results[owner]["status"] == "queued":
                samples[context.run_id][owner]["before_start_flush_ms"] += elapsed

    async def flush(sink, run_id=None):
        started = perf_counter()
        try:
            await original_flush(sink, run_id)
        finally:
            record("event_flush_ms", started)

    def write(path, value):
        started = perf_counter()
        try:
            original_write(path, value)
        finally:
            record("json_write_ms", started)

    patch.setattr(EventSink, "flush", flush)
    patch.setattr(checkpoints, "write_state_json", write)
    return samples


def milliseconds(start, end):
    return round((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() * 1000)


def times(run, history, ledger, persistence):
    events = history["events"]

    def timestamp(kind, call_id=None):
        return next(
            event["timestamp"]
            for event in events
            if event["event"] == kind and (call_id is None or event["call_id"] == call_id)
        )

    final = next(
        event["timestamp"]
        for event in events
        if event["event"] == "model_request" and event["actor"] == "main" and event["data"]["finalization"]
    )
    bounds = [
        run["created_at"],
        timestamp("run_started"),
        timestamp("subagent_queued"),
        timestamp("report_started"),
        final,
        run["ended_at"],
    ]
    phases = {
        phase: milliseconds(start, end) for phase, start, end in zip(PHASES, bounds[:-1], bounds[1:], strict=True)
    }
    experts = {}
    for task in history["subtasks"]:
        task_id = task["call_id"]
        requests = [request for request in ledger["requests"].values() if request["task_id"] == task_id]
        tools = [
            event["data"] for event in events if event["event"] == "after_tool" and event["parent_call_id"] == task_id
        ]
        queued, running, ended = (
            timestamp(event, task_id) for event in ("subagent_queued", "subagent_running", "subagent_completed")
        )
        gates = [
            event["data"]["queue_wait_ms"]
            for event in events
            if event["event"] == "scheduler_started"
            and event["call_id"] == task_id
            and event["data"]["resource"] == "expert"
        ]
        experts[task["target"]] = dict(
            queue_ms=milliseconds(queued, running),
            gate_wait_ms=sum(gates),
            event_flush_ms=round(persistence[task_id]["event_flush_ms"]),
            before_start_flush_ms=round(persistence[task_id]["before_start_flush_ms"]),
            json_write_ms=round(persistence[task_id]["json_write_ms"]),
            execution_ms=milliseconds(running, ended),
            model_wait_ms=sum(request["queue_wait_ms"] or 0 for request in requests),
            model_ms=sum(request["elapsed_ms"] or 0 for request in requests),
            tool_ms=round(sum(tool.get("elapsed_ms", 0) for tool in tools)),
            tools=[dict(name=tool["tool_name"], elapsed_ms=round(tool.get("elapsed_ms", 0))) for tool in tools],
        )
    return dict(
        wall_ms=milliseconds(run["created_at"], run["ended_at"]),
        phases_ms=phases,
        experts=experts,
        model_calls=ledger["totals"]["invocations"],
        model_calls_by_actor={
            actor: sum(row["actor"] == actor for row in ledger["requests"].values()) for actor in ["main", *experts]
        },
    )


def check_evidence(payload):
    (metric,) = [source for source in payload["sources"] if source.get("metric")]
    inputs = [payload["sources"][index] for index in metric["inputs"]]
    if metric["metric"]["result"] != "0.2" or [source["kind"] for source in inputs] != ["sql", "document"]:
        raise RuntimeError("The calculated change or its lineage was not preserved")
    if (
        not inputs[0]["query"]
        or inputs[1]["files"] != ["uploads/promo.xlsx"]
        or inputs[1]["locator"]["sheet"] != "Sheet"
        or inputs[1]["locator"]["row"] != 2
    ):
        raise RuntimeError("The SQL or worksheet position is missing")
    (finding,) = payload["findings"]
    if finding["verdict"] != "证据不足" or len(finding["sources"]) != 2:
        raise RuntimeError("The review verdict or references were not preserved")


async def wait_for_run(client, run_id, timeout):
    async with asyncio.timeout(timeout):
        while True:
            run = (await client.get(f"/api/runs/{run_id}")).raise_for_status().json()
            if run["status"] not in ("queued", "running"):
                return run
            await asyncio.sleep(0.2)


async def benchmark(env, patch, repeats, scripted_model, call):
    from agent import llm
    from api import server

    env.configure(patch)
    setup_providers(patch)
    persistence = observe_persistence(patch)
    policy = server.load_runtime_policy()
    patch.setattr(
        server,
        "load_runtime_policy",
        lambda: policy.model_copy(update={"sql": policy.sql.model_copy(update={"allowed_tables": ["orders"]})}),
    )
    parent = scripted_model(responses=[])
    expert = benchmark_model(scripted_model, call)
    patch.setattr(llm, "create_role_model", lambda role: {"MAIN": parent, "SUB": expert}[role])
    await env.migrate()
    measurements = []
    evidence = None
    async with env.client() as client:
        for index in range(1, repeats + 1):
            parent.responses = [call("update_required_work", {"updates": PLAN}, "plan"), AIMessage(content=ANSWER)]
            thread = (await client.post("/api/threads")).json()["thread_id"]
            upload = await client.post(
                "/api/upload", data={"thread_id": thread}, files={"files": ("promo.xlsx", workbook_bytes())}
            )
            upload.raise_for_status()
            submission = await client.post(
                "/api/task",
                json=dict(
                    thread_id=thread, query=QUESTION, required_sources=["db", "search"], required_uploads=["promo.xlsx"]
                ),
            )
            submission.raise_for_status()
            run_id = submission.json()["run_id"]
            run = await wait_for_run(client, run_id, policy.timeouts.total_seconds + policy.timeouts.shutdown_seconds)
            if run["status"] != "completed" or run["completion"]["status"] != "complete" or parent.responses:
                raise RuntimeError(
                    f"Replay {index} did not finish the full workflow: {run['error'] or run['completion']}"
                )
            history = (await client.get(f"/api/runs/{run_id}/history")).raise_for_status().json()
            evidence = (await client.get(f"/api/runs/{run_id}/evidence")).raise_for_status().json()
            check_evidence(evidence)
            directory = env.root / "output" / run["workspace"]
            ledger = json.loads((directory / "model-requests.json").read_text(encoding="utf-8"))
            measurement = times(run, history, ledger, persistence[run_id])
            measurement["completed_items"] = len(run["required_work"])
            measurements.append(measurement)
            print(f"Replay {index}/{repeats}: {measurement['wall_ms'] / 1000:.2f}s", flush=True)
    return measurements, evidence


def render_report(measurements):
    phases = {key: median(row["phases_ms"][key] for row in measurements) for key in PHASES}
    winner = max(phases, key=phases.get)
    text = [
        "# 促销复盘离线基准",
        "",
        "样例使用脚本模型、模拟 MySQL 与搜索响应，以及实际 Excel 解析和运行记录。耗时反映这台机器上的离线执行。",
        "同一案例重复运行。对照期 100，活动期 120，实际变化率 20%，促销因果证据不足。",
        "",
        f"中位总耗时 {median(row['wall_ms'] for row in measurements) / 1000:.2f} 秒。"
        f"最长阶段为{PHASES[winner]}，中位耗时 {phases[winner] / 1000:.2f} 秒。",
        "",
        f"模型调用数为每轮 {'、'.join(str(row['model_calls']) for row in measurements)} 次。"
        f"完成事项数为每轮 {'、'.join(str(row['completed_items']) for row in measurements)} 项。",
        "",
        "| 运行阶段 | 中位耗时（秒） |",
        "| --- | ---: |",
    ]
    text.extend(f"| {PHASES[key]} | {value / 1000:.2f} |" for key, value in phases.items())
    text.extend(
        [
            "",
            "各专家的执行区间可能重叠。模型与工具耗时包含在对应专家的执行区间内。",
            "",
            "签发至启动含启动前事件落库等待。事件落库等待统计 flush 调用的等待时长，"
            "JSON 写入统计序列化、同步落盘和文件替换。两项可能与其他专家的执行区间重叠。",
            "",
            "| 专家 | 签发至启动（秒） | 执行（秒） | 等待执行槽（秒） | 模型等待（秒） | 模型执行（秒） | 工具（秒） | 等待事件落库（秒） | 其中启动前（秒） | JSON 写入（秒） |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for expert in measurements[0]["experts"]:
        values = [
            median(row["experts"][expert][key] for row in measurements) / 1000
            for key in (
                "queue_ms",
                "execution_ms",
                "gate_wait_ms",
                "model_wait_ms",
                "model_ms",
                "tool_ms",
                "event_flush_ms",
                "before_start_flush_ms",
                "json_write_ms",
            )
        ]
        text.append(f"| {expert} | " + " | ".join(f"{value:.2f}" for value in values) + " |")
    return "\n".join(text) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-dir", type=Path, required=True, help="A new directory under output/")
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    output = ROOT / "output"
    report_dir = confined_path(str(args.report_dir.absolute()), output)
    if report_dir == output.resolve():
        parser.error("--report-dir must be a new subdirectory of output/")
    report_dir.mkdir(parents=True, exist_ok=False)
    sys.path.insert(0, str(ROOT / "tests"))
    from conftest import pytest_configure, pytest_unconfigure
    from runtime_fixtures import OfflineEnvironment
    from scripted_model import ScriptedModel, call

    pytest_configure(None)
    try:
        with TemporaryDirectory(prefix="multi-agent-promotion-") as directory, MonkeyPatch.context() as patch:
            measurements, evidence = asyncio.run(
                benchmark(OfflineEnvironment(Path(directory)), patch, args.runs, ScriptedModel, call)
            )
    finally:
        pytest_unconfigure(None)
    write_json(report_dir / "report.json", dict(case="promotion", runs=measurements))
    write_json(report_dir / "evidence.json", evidence)
    write_text(report_dir / "report.md", render_report(measurements))
    print(report_dir / "report.md")


if __name__ == "__main__":
    main()
