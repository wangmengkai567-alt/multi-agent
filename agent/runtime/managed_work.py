"""Run a registered analysis plan using the existing delegation and evidence lifecycle."""

import asyncio

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage
from pydantic import Field

from agent.runtime.context import get_run_context
from agent.runtime.evidence_protocol import EvidenceError
from agent.runtime.hooks import HookRejected
from agent.runtime.policies import BudgetExceeded, PolicyError, reserve_calls
from agent.runtime.required_work import (
    VerificationBasis,
    WorkInput,
    WorkUpdate,
    _indexed_completion,
    apply_work_updates,
    limit_required_work,
)

EVIDENCE_KINDS = {
    "document": {"document", "record"},
    "db": {"sql"},
    "search": {"web"},
    "analysis": {"calculation"},
    "review": {"record"},
}
PARALLEL_EXPERTS = frozenset(("document", "db", "search"))
PARALLEL_WIDTH = 2


class ManagedExpertResult(WorkInput):
    result: str = Field(min_length=1)
    completion_basis: list[VerificationBasis]


RESULT_INSTRUCTION = (
    "仅返回 JSON 对象 result 与 completion_basis。result 写本分工结论和限制。"
    "completion_basis 每项填写从 0 开始的 condition_index、实际 result 和本分工 sources 的 source_indexes。"
    "每项条件单独确认，只提交已实际完成并有证据的条件，缺少依据时留空。"
    "只引用自身 sources，当前来源序号从 0 开始；上游材料仅供分析。"
)


def prepare_managed_work(context, updates):
    if not any(update.expert is not None for update in updates):
        return False
    if context.required_work or context.task_results:
        raise PolicyError("自动执行计划须在首次委派前一次登记")
    by_id = {update.item_id: update for update in updates}
    for update in updates:
        kinds = {condition.evidence_kind for condition in update.completion_conditions or ()}
        if update.status != "pending" or not kinds:
            raise PolicyError("自动执行计划的每个事项须从 pending 开始并有明确完成条件")
        if kinds == {"delivery"} and update.expert is None:
            if not update.dependencies:
                raise PolicyError("报告交付事项须依赖实际取证或分析")
            continue
        if update.expert is None or update.expert not in context.expert_contract:
            raise PolicyError("自动执行计划的取证与分析事项须指定已注册专家")
        if not kinds <= EVIDENCE_KINDS[update.expert]:
            raise PolicyError("完成条件的来源类型须与指定专家匹配")
        dependencies = [by_id.get(key) for key in update.dependencies or ()]
        if any(parent is not None and parent.expert is None for parent in dependencies):
            raise PolicyError("取证与分析事项不能依赖报告交付")
        if context.expert_contract[update.expert]["execution"]["requires_dependencies"] and not dependencies:
            raise PolicyError("分析和核验事项须依赖已取证的事项")
    if not any(
        update.expert is not None and update.status == "pending" and not update.dependencies for update in updates
    ):
        raise PolicyError("自动执行计划须包含可独立启动的取证事项")
    return True


def _ready_work(context, running_experts):
    available = PARALLEL_WIDTH - len(running_experts)
    if available <= 0 or any(expert not in PARALLEL_EXPERTS for expert in running_experts):
        return []
    items = context.required_work
    ready = [
        item
        for item in items.values()
        if item["expert"]
        and item["status"] == "pending"
        and all(items[key]["status"] == "completed" for key in item["dependencies"])
    ]
    if not running_experts and ready and ready[0]["expert"] not in PARALLEL_EXPERTS:
        return ready[:1]
    return [item for item in ready if item["expert"] in PARALLEL_EXPERTS][:available]


def _finish_work(context, item_id):
    item = context.required_work[item_id]
    row = context.task_results[item["task_ids"][-1]]
    if row["status"] != "completed":
        return
    entries = [VerificationBasis.model_validate(entry) for entry in row["work_basis"]]
    try:
        completion = _indexed_completion(context, item_id, entries)
    except (PolicyError, EvidenceError) as error:
        limit_required_work(context, [item_id], "evidence_validation", str(error))
        return
    apply_work_updates(context, [completion])


class ManagedWorkMiddleware(AgentMiddleware):
    def __init__(self, experts):
        self.experts = experts

    async def _execute(self, context, item):
        item_id = item["item_id"]
        try:
            reserve_calls("tool")
            await self.experts[item["expert"]].ainvoke(
                dict(messages=[HumanMessage(content=item["goal"])], work_item_id=item_id)
            )
        except (BudgetExceeded, HookRejected, PolicyError) as error:
            with context.budget_lock:
                if context.required_work[item_id]["status"] == "in_progress":
                    limit_required_work(context, [item_id], "work_not_admitted", str(error))
            return
        _finish_work(context, item_id)

    def before_model(self, state, runtime):
        if get_run_context().managed_work:
            asyncio.run(self.abefore_model(state, runtime))

    async def abefore_model(self, state, runtime):
        context = get_run_context()
        if not context.managed_work or context.report_started:
            return
        running = {}
        async with asyncio.TaskGroup() as group:
            while True:
                ready = _ready_work(context, running.values())
                if ready:
                    apply_work_updates(
                        context, [WorkUpdate(item_id=item["item_id"], status="in_progress") for item in ready]
                    )
                    for item in ready:
                        task = group.create_task(self._execute(context, item))
                        running[task] = item["expert"]
                if not running:
                    break
                finished, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                for task in finished:
                    del running[task]
        blocked = [
            item["item_id"] for item in context.required_work.values() if item["expert"] and item["status"] == "pending"
        ]
        if blocked:
            limit_required_work(context, blocked, "dependency_incomplete", "前置事项尚未取得通过校验的结果")
