"""Run-owned requirements and completion claims; control state is never factual evidence."""

import json
from copy import deepcopy
from hashlib import sha256
from typing import Annotated, Literal

from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from agent.runtime.checkpoints import write_json
from agent.runtime.context import get_run_context
from agent.runtime.contracts import assert_contract
from agent.runtime.evidence_protocol import EvidenceError, evidence_tool, validate_record
from agent.runtime.hooks import active_call
from agent.runtime.policies import PolicyError


class WorkInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CompletionCondition(WorkInput):
    description: str = Field(min_length=1)
    evidence_kind: Literal["document", "record", "web", "sql", "calculation", "delivery"] = Field(
        description="必填来源类型：上传文档及PDF用document，联网核验用web，文件交付用delivery；其余为record/sql/calculation。"
    )
    page_required: bool = Field(
        default=False,
        description="仅web证据要求读取网页正文时为true。PDF页码/章节写入description，document必须为false。",
    )

    @model_validator(mode="after")
    def valid_page_requirement(self):
        if not self.description.strip():
            raise ValueError("完成条件description不能为空")
        if self.page_required and self.evidence_kind != "web":
            raise ValueError("page_required仅用于web网页正文；PDF页码/章节写入description，document应设为false")
        return self


class SourceReference(WorkInput):
    task_id: str = Field(min_length=1)
    call_id: str = Field(min_length=1)
    source_key: str = Field(min_length=1)


class CompletionBasis(WorkInput):
    condition_index: int = Field(ge=0)
    result: str = Field(min_length=1)
    sources: list[SourceReference] = Field(default_factory=list)


class VerificationBasis(WorkInput):
    condition_index: int = Field(ge=0)
    result: str = Field(min_length=1, description="一句话说明本条件的实际结果及范围。")
    source_indexes: list[Annotated[int, Field(ge=0)]] = Field(
        min_length=1, description="填当前事项 available_sources 中的 source_index；只引用支持本条结果的必要来源。"
    )


class VerificationHandoff(WorkInput):
    next_item_id: str = Field(min_length=1, description="下一项已具备前置执行条件的核验事项 ID。")
    completion_basis: list[VerificationBasis] = Field(min_length=1, description="当前事项每条条件的结果及来源序号。")


class FinalVerification(WorkInput):
    item_id: str
    completion_basis: list[VerificationBasis] = Field(min_length=1)


class VerificationReport(WorkInput):
    answer: str = Field(min_length=1)
    verification: list[FinalVerification] = Field(default_factory=list)


class WorkUpdate(WorkInput):
    item_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
    status: Literal["pending", "in_progress", "completed", "unfinished"]
    goal: str | None = None
    user_requirement: str | None = None
    expert: Literal["document", "db", "search", "analysis", "review"] | None = None
    dependencies: list[str] | None = None
    completion_conditions: list[CompletionCondition] | None = None
    progress: str = ""
    completion_basis: list[CompletionBasis] = Field(default_factory=list)


DEFINITION_FIELDS = ("goal", "user_requirement", "expert", "dependencies", "completion_conditions")


def active_work_item(context):
    with context.budget_lock:
        return next((key for key, item in context.required_work.items() if item["status"] == "in_progress"), None)


def _check_dependencies(items):
    visiting, visited = set(), set()

    def visit(key):
        if key in visiting:
            raise PolicyError("必做事项依赖不能形成循环")
        if key in visited:
            return
        visiting.add(key)
        for dependency in items[key]["dependencies"]:
            if dependency not in items:
                raise PolicyError("必做事项引用了未登记的依赖：" + dependency)
            visit(dependency)
        visiting.remove(key)
        visited.add(key)

    for key in items:
        visit(key)


def _owned_sources(context, item):
    """Expose source identities from accepted tool records, never from generated handoff text."""
    sources = []
    for task_id in item["task_ids"]:
        row = context.task_results.get(task_id)
        if (
            row is None
            or row["run_id"] != context.run_id
            or row["thread_id"] != context.thread_id
            or row["call_id"] != task_id
            or row["work_item_id"] != item["item_id"]
        ):
            raise EvidenceError("事项关联的分工不属于本轮运行")
        if row["status"] not in ("completed", "failed", "cancelled", "interrupted"):
            raise EvidenceError("事项关联的分工尚未结束，不能确认其完成依据")
        for record in row["evidence"]:
            validate_record(record, context)
            if record["task_id"] != task_id:
                raise EvidenceError("事项证据的分工归属不一致")
            if not record["executed"] or record["status"] != "completed":
                continue
            for source in record["sources"]:
                if source not in row["sources"]:
                    continue  # Rejected collections cannot contribute completion evidence.
                sources.append(
                    dict(
                        task_id=task_id,
                        call_id=record["call_id"],
                        source_key=source["key"],
                        kind=source["kind"],
                        retrieval=source["retrieval"],
                        url=source["url"],
                        locator=deepcopy(source["locator"]),
                        evidence_note=record["evidence_note"],
                    )
                )
    return sources


def _completion_errors(context, item, *, delivery_pending=False):
    try:
        conditions = [CompletionCondition.model_validate(value).model_dump() for value in item["completion_conditions"]]
        basis = [CompletionBasis.model_validate(value).model_dump() for value in item["completion_basis"]]
    except (KeyError, TypeError, ValidationError) as error:
        return ["完成条件或依据无法核实：" + str(error)]
    if not conditions:
        return ["事项缺少完成条件，不能确认完成"]
    indexes = [entry["condition_index"] for entry in basis]
    if sorted(indexes) != list(range(len(conditions))):
        errors = [
            f"完成条件 {index + 1}（{condition['description']}）：缺少单独的完成依据"
            for index, condition in enumerate(conditions)
            if index not in indexes
        ]
        return errors + (
            ["完成依据重复或引用不存在的条件"]
            if len(set(indexes)) != len(indexes) or set(indexes) - set(range(len(conditions)))
            else []
        )
    try:
        sources = _owned_sources(context, item)
    except (EvidenceError, KeyError, TypeError, ValidationError, OSError) as error:
        return ["完成依据无法核实：" + str(error)]
    errors = []
    if any(condition["evidence_kind"] == "document" for condition in conditions):
        from agent.runtime.document_work import incomplete_required_pdfs

        errors.extend(
            "必需 PDF 尚未完整读取或仍有识别缺口：" + reference for reference in incomplete_required_pdfs(context, item)
        )
    for entry in basis:
        condition = conditions[entry["condition_index"]]
        label = f"完成条件 {entry['condition_index'] + 1}（{condition['description']}）："
        if not entry["result"].strip():
            errors.append(label + "缺少实际结果说明")
        if condition["evidence_kind"] == "delivery":
            if delivery_pending:
                continue
            draft = context.delivery_draft
            path = context.work_dir / "answer.md"
            artifact = (draft or {}).get("artifact", {})
            digest = sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            if (
                entry["sources"]
                or digest is None
                or artifact.get("path") != "answer.md"
                or artifact.get("status") != "completed"
                or artifact.get("file_digest") != digest
                or artifact.get("content_digest") != digest
                or draft.get("delivered_content_digest") != digest
            ):
                errors.append(label + "尚无本轮正文与 Markdown 一致的实际交付记录")
            continue
        if not entry["sources"]:
            errors.append(label + "缺少实际工具来源，模型知识或文字自述不能作为完成依据")
        for reference in entry["sources"]:
            source = next(
                (source for source in sources if all(source[key] == value for key, value in reference.items())),
                None,
            )
            if source is None:
                errors.append(label + "来源不属于该事项关联的实际分工或未通过证据校验")
            elif source["kind"] != condition["evidence_kind"]:
                errors.append(label + "来源类型不满足完成条件")
            elif condition["page_required"] and source["retrieval"] != "page":
                errors.append(label + "需要实际页面正文，搜索摘要不满足条件")
    return errors


def _work_diagnostics(context, item, rows):
    from agent.runtime.document_work import document_progress

    first = next((row["first_failure"] for row in rows if row["first_failure"]), None)
    reading = []
    if any(condition["evidence_kind"] == "document" for condition in item.get("completion_conditions", [])):
        live_task = rows[-1]["call_id"] if rows and rows[-1]["status"] in ("queued", "running") else None
        reading = [
            dict(
                reference=state["reference"],
                total_pages=state["pages"],
                paginated=state["paginated"],
                catalog_read=bool(state["catalog_records"]),
                read_ranges=state["read_ranges"],
                unread_ranges=state["unread_ranges"],
                has_recognition_gaps=bool(state["missing"]),
            )
            for state in document_progress(context, item, task_id=live_task)
            if state["visual"]
        ]
    return first, reading


def _reading_reason(reading):
    def ranges_text(ranges):
        return "、".join(str(start) if start == end else f"{start}–{end}" for start, end in ranges)

    parts = ["目录成功" if reading["catalog_read"] else "目录未读"] if reading["paginated"] else []
    parts.append("已读取第" + ranges_text(reading["read_ranges"]) + "页" if reading["read_ranges"] else "正文未读")
    if reading["unread_ranges"]:
        parts.append("未读第" + ranges_text(reading["unread_ranges"]) + "页")
    elif reading["total_pages"] is None:
        parts.append("页数未知")
    if reading["has_recognition_gaps"]:
        parts.append("已选范围仍有识别缺口")
    return "读取范围：" + reading["reference"] + "：" + "；".join(parts)


def required_work_summary(context, *, execution_status=None, terminal_reason=None):
    """Public projection only; never expose evidence, source text, parameters or completion claims."""
    from agent.runtime.events import sanitize

    items = getattr(context, "required_work", None)
    if items is None:
        return None  # Historical runs without a recorded summary remain unknown.
    if isinstance(items, list):
        # Service interruption reads the already-public durable projection, without restoring execution state.
        summary = deepcopy(items)
    else:
        with context.budget_lock:
            summary = []
            for key, item in items.items():
                rows = [context.task_results.get(task_id) for task_id in item.get("task_ids", [])]
                owned = [
                    row
                    for row in rows
                    if row
                    and row.get("run_id") == context.run_id
                    and row.get("thread_id") == context.thread_id
                    and row.get("work_item_id") == key
                ]
                delivery_only = bool(item.get("completion_conditions")) and all(
                    condition["evidence_kind"] == "delivery" for condition in item["completion_conditions"]
                )
                state = item.get("status", "unknown")
                reasons = list(item.get("validation_errors", []))
                if state != "completed":
                    reasons.extend(value for value in (item.get("permission_conflict"), item.get("progress")) if value)
                    reasons.extend(row["error"] for row in owned if row.get("error"))
                else:
                    reasons = []
                first, reading = _work_diagnostics(context, item, owned)
                ending = item.get("progress") or next((row["error"] for row in reversed(owned) if row.get("error")), "")
                if first:
                    reasons.append("首个失败点：" + first["message"])
                reasons.extend(_reading_reason(entry) for entry in reading)
                if ending and state != "completed":
                    reasons.append("取证结束：" + ending)
                summary.append(
                    sanitize(
                        dict(
                            item_id=key,
                            goal=item.get("goal") or key,
                            status=state,
                            delegation_status=(owned[-1]["status"] if owned else "unknown")
                            if rows
                            else "not_required"
                            if delivery_only
                            else "not_started",
                            task_ids=list(item.get("task_ids", [])),
                            reason_code=first["code"]
                            if first and state != "completed"
                            else item.get("budget_reason")
                            or ("network_forbidden" if item.get("permission_conflict") else ""),
                            first_failure=first,
                            reading=reading,
                            termination_reason=ending if state != "completed" else "",
                            termination_code=item.get("budget_reason", ""),
                            reasons=list(dict.fromkeys(reasons)),
                            delivery_required=any(
                                condition["evidence_kind"] == "delivery"
                                for condition in item.get("completion_conditions", [])
                            ),
                        )
                    )
                )
    if execution_status in ("cancelled", "timed_out", "interrupted", "failed"):
        reason = (
            terminal_reason
            or {
                "cancelled": "本轮已由用户取消",
                "timed_out": "本轮达到总时限",
                "interrupted": "本轮执行被中断",
                "failed": "本轮执行失败",
            }[execution_status]
        )
        for item in summary:
            if item["status"] != "completed" or item["delivery_required"]:
                item["status"] = "unfinished"
                item["termination_reason"] = sanitize(reason)
                item["termination_code"] = execution_status
                item["reasons"] = list(dict.fromkeys([*item["reasons"], "最终结束：" + sanitize(reason)]))
                if item["delegation_status"] in ("queued", "running"):
                    item["delegation_status"] = "cancelled" if execution_status == "cancelled" else "interrupted"
    return summary


def _save(context, items):
    from agent.runtime.events import make_event

    previous = required_work_summary(context)
    write_json(
        context.work_dir / "results" / "required_work.json", dict(run_id=context.run_id, items=list(items.values()))
    )
    context.required_work = items
    summary = required_work_summary(context)
    if context.event_sink and summary != previous:
        old = {item["item_id"]: item for item in previous}
        event = make_event(
            context.thread_id,
            context.run_id,
            "required_work_updated",
            "必做事项状态已更新",
            call_id=context.run_id,
        )
        # Each item is already sanitized; retain the full list rather than truncating it at the event list limit.
        event["data"] = dict(
            required_work=summary,
            changed_items=[item["item_id"] for item in summary if old.get(item["item_id"]) != item],
        )
        context.event_sink.submit(event)


def review_required_work(context, *, delivery_pending=False):
    """Recheck every requirement; only file delivery may be deferred until the atomic save."""
    with context.budget_lock:
        if not isinstance(context.required_work, dict):
            raise PolicyError("运行级事项状态缺失，不能确认完整完成")
        items = deepcopy(context.required_work)
        checked, visiting, pending_delivery = set(), set(), []

        def confirm(key):
            if key in checked:
                return
            if key in visiting:
                raise PolicyError("必做事项依赖不能形成循环")
            visiting.add(key)
            item = items[key]
            errors = []
            try:
                update = WorkUpdate.model_validate(
                    {
                        name: item[name]
                        for name in ("item_id", "status", *DEFINITION_FIELDS, "progress", "completion_basis")
                    }
                )
                if (
                    update.item_id != key
                    or not update.goal
                    or not update.user_requirement
                    or update.dependencies is None
                ):
                    raise ValueError("事项身份或定义缺失")
                if not update.completion_conditions:
                    raise ValueError("事项缺少完成条件")
            except (KeyError, TypeError, ValueError) as error:
                errors.append("事项状态或定义无法核实：" + str(error))
            else:
                for dependency in item["dependencies"]:
                    if dependency in items:
                        confirm(dependency)
                    if dependency not in items or items[dependency]["status"] != "completed":
                        errors.append("前置事项尚未完成：" + dependency)
                conditions = item["completion_conditions"]
                delivery_indexes = [
                    i for i, condition in enumerate(conditions) if condition["evidence_kind"] == "delivery"
                ]
                if delivery_indexes:
                    # Only the runtime can supply delivery evidence, after validating the exact saved body.
                    item["completion_basis"] = [
                        entry for entry in item["completion_basis"] if entry["condition_index"] not in delivery_indexes
                    ] + [
                        dict(condition_index=i, result="本轮最终正文与 answer.md 字节及交付记录一致", sources=[])
                        for i in delivery_indexes
                    ]
                elif item["status"] != "completed":
                    state = "尚未启动" if not item["task_ids"] else "已委派，但尚未确认完成"
                    errors.extend(item["validation_errors"] or [item["progress"] or state])
                if (
                    any(condition["evidence_kind"] == "web" for condition in conditions)
                    and not context.task_contract.network_allowed
                ):
                    errors.append("用户要求外部核验，但本轮禁止联网")
                errors.extend(_completion_errors(context, item, delivery_pending=delivery_pending))
                if delivery_indexes and delivery_pending and not errors:
                    pending_delivery.append(key)
            item.update(
                status="unfinished" if errors else "completed",
                ready_for_delegation=False,
                validation_errors=list(dict.fromkeys(errors)),
            )
            visiting.remove(key)
            checked.add(key)

        for key in items:
            confirm(key)
        unfinished = [
            dict(
                item_id=key,
                goal=item.get("goal") or key,
                user_requirement=item.get("user_requirement") or "事项要求缺失",
                task_ids=list(item.get("task_ids", [])),
                reasons=item["validation_errors"],
            )
            for key, item in items.items()
            if item["status"] != "completed"
        ]
        return dict(items=items, unfinished=unfinished, pending_delivery=pending_delivery)


def confirm_required_work_delivery(context, answer):
    """Commit rechecked work only after the final Markdown and body actually agree."""
    from agent.runtime.completion import validate_delivery

    with context.budget_lock:
        validate_delivery(context, answer)
        review = review_required_work(context)
        _save(context, review["items"])
        return review


def associate_work_task(context, item_id, task_id):
    """The delegation lifecycle binds its issued identity before the expert starts."""
    if item_id is None:
        return
    with context.budget_lock:
        context.check_active()
        items = deepcopy(context.required_work)
        item = items[item_id]
        if item["status"] != "in_progress":
            raise PolicyError("只能向当前执行中的事项关联实际分工")
        row = context.task_results[task_id]
        if (
            row["work_item_id"] != item_id
            or row["run_id"] != context.run_id
            or row["thread_id"] != context.thread_id
            or row["call_id"] != task_id
        ):
            raise PolicyError("分工身份与本轮事项不一致")
        item["task_ids"].append(task_id)
        item["ready_for_delegation"] = False
        _save(context, items)


def apply_work_updates(context, updates, *, transition=None, final_verification=False):
    """Definitions are append-only; only runtime-validated claims can reach completed."""
    call = active_call.get()
    if call and call.task_id:
        raise PolicyError("只有主 Agent 可以更新运行级必做事项")
    with context.budget_lock:
        context.check_active()
        assert_contract(context)
        if context.report_started and not final_verification:
            raise PolicyError("最终汇总已开始，不能再更新事项或启动分工")
        if not updates or len({update.item_id for update in updates}) != len(updates):
            raise PolicyError("事项更新不能为空，也不能重复更新同一事项")
        items = deepcopy(context.required_work)
        for update in updates:
            values = update.model_dump()
            key = update.item_id
            if key not in items:
                if (
                    not update.goal
                    or not update.goal.strip()
                    or not update.user_requirement
                    or not update.user_requirement.strip()
                    or not update.completion_conditions
                ):
                    raise PolicyError("新增事项必须保留目标、对应用户要求和可核对的完成条件")
                items[key] = dict(
                    item_id=key,
                    goal=update.goal,
                    user_requirement=update.user_requirement,
                    expert=update.expert,
                    dependencies=update.dependencies or [],
                    completion_conditions=values["completion_conditions"],
                    task_ids=[],
                )
            else:
                for field in DEFINITION_FIELDS:
                    if values[field] is not None and values[field] != items[key][field]:
                        raise PolicyError("已登记事项的要求、依赖和完成条件不能被改写或删除")
                if items[key]["status"] == "completed":
                    raise PolicyError("已确认完成的事项不能被覆盖")
            if update.status != "completed" and update.completion_basis:
                raise PolicyError("只有请求确认完成时才提交完成依据")
            if update.status == "unfinished" and not update.progress.strip():
                raise PolicyError("标记未完成时必须说明进度及未完成原因")
            if update.status == "in_progress" and items[key]["task_ids"]:
                from agent.runtime.document_work import check_work_continuation

                check_work_continuation(context, items[key])
            items[key].update(
                status=update.status,
                ready_for_delegation=update.status == "in_progress",
                progress=update.progress,
                completion_basis=values["completion_basis"],
                validation_errors=[],
                permission_conflict="",
                budget_reason="",
            )
        _check_dependencies(items)
        document_ids = {
            key
            for key, item in items.items()
            if any(condition["evidence_kind"] == "document" for condition in item["completion_conditions"])
        }
        # 全文必读是整轮要求，最后一个文档事项关闭前核对尚未读取的文件。
        closing_document_id = None
        if all(items[key]["status"] == "completed" for key in document_ids):
            closing_document_id = next(
                (update.item_id for update in reversed(updates) if update.item_id in document_ids), None
            )

        # Process dependencies first, including items registered in the same call.
        checked = set()

        def confirm(key):
            if key in checked:
                return
            item = items[key]
            for dependency in item["dependencies"]:
                confirm(dependency)
            checked.add(key)
            if any(condition["evidence_kind"] == "web" for condition in item["completion_conditions"]):
                if not context.task_contract.network_allowed:
                    item["permission_conflict"] = "用户要求外部核验，但本轮禁止联网"
                    item["status"] = "unfinished"
                    item["validation_errors"] = [item["permission_conflict"]]
                    return
            if item["status"] not in ("in_progress", "completed"):
                return
            errors = ["前置事项尚未完成：" + dep for dep in item["dependencies"] if items[dep]["status"] != "completed"]
            if item["status"] == "completed":
                errors.extend(_completion_errors(context, item))
            if key == closing_document_id and not errors:
                from agent.runtime.document_work import unread_required_pdfs

                errors.extend(
                    "本轮必需 PDF 尚未完整读取或仍有识别缺口：" + reference
                    for reference in unread_required_pdfs(context)
                )
            if errors:
                item["status"], item["validation_errors"] = "unfinished", errors

        for key in items:
            confirm(key)
        if not context.managed_work and sum(item["status"] == "in_progress" for item in items.values()) > 1:
            raise PolicyError("串行委派同一时刻只能有一个执行中的事项")
        if transition is not None:
            current, following = (items[key] for key in transition)
            if current["status"] != "completed" or following["status"] != "in_progress":
                reasons = current["validation_errors"] + following["validation_errors"]
                raise PolicyError("本次交接未通过证据校验：" + "；".join(reasons))
        _save(context, items)
        return required_work_snapshot(context)


def verification_handoff(context):
    """Find web work that the coordinator can select while confirming its current evidence."""
    from agent.runtime.document_work import incomplete_required_pdfs

    with context.budget_lock:
        if context.report_started or context.task_contract is None or not context.task_contract.network_allowed:
            return None
        current_id = active_work_item(context)
        if current_id is None:
            return None
        current = context.required_work[current_id]
        if current["ready_for_delegation"] or not current["task_ids"]:
            return None
        task = context.task_results[current["task_ids"][-1]]
        if (
            task["target"] not in ("document", "search")
            or task["status"] not in ("completed", "failed")
            or not task["evidence_accepted"]
            or not task["sources"]
            or incomplete_required_pdfs(context, current)
        ):
            return None
        candidates = [
            item_id
            for item_id, row in context.required_work.items()
            if row["status"] == "pending"
            and any(condition["evidence_kind"] == "web" for condition in row["completion_conditions"])
            and all(
                dep == current_id or context.required_work[dep]["status"] == "completed" for dep in row["dependencies"]
            )
        ]
        return (current_id, candidates) if candidates else None


def apply_verification_handoff(context, handoff):
    request = VerificationHandoff.model_validate(handoff)
    with context.budget_lock:
        selection = verification_handoff(context)
        if selection is None:
            raise PolicyError("当前没有可在证据交接后立即委派的核验事项")
        current_id, candidates = selection
        if request.next_item_id not in candidates:
            raise PolicyError("只能选择当前可接续的核验事项")
        updates = [
            _indexed_completion(context, current_id, request.completion_basis),
            WorkUpdate(item_id=request.next_item_id, status="in_progress"),
        ]
        apply_work_updates(context, updates, transition=(current_id, request.next_item_id))


def _indexed_completion(context, item_id, entries):
    item = context.required_work[item_id]
    available = _owned_sources(context, item)
    conditions = item["completion_conditions"]
    basis = []
    for entry in entries:
        if entry.condition_index >= len(conditions):
            raise PolicyError("完成依据引用了不存在的条件")
        if any(index >= len(available) for index in entry.source_indexes):
            raise PolicyError("完成依据的 source_index 超出当前事项已核验的来源范围")
        page_required = conditions[entry.condition_index]["page_required"]
        references = [
            SourceReference(**{key: available[index][key] for key in SourceReference.model_fields})
            for index in entry.source_indexes
            if not page_required or available[index]["retrieval"] == "page"
        ]
        basis.append(CompletionBasis(condition_index=entry.condition_index, result=entry.result, sources=references))
    return WorkUpdate(item_id=item_id, status="completed", completion_basis=basis)


def final_verification_items(snapshot):
    completed = {item["item_id"] for item in snapshot["items"] if item["status"] == "completed"}
    return tuple(
        item["item_id"]
        for item in snapshot["items"]
        if item["status"] != "completed"
        and item["completion_conditions"]
        and all(condition["evidence_kind"] == "web" for condition in item["completion_conditions"])
        and all(dependency in completed for dependency in item["dependencies"])
        and all(
            any(
                source["kind"] == "web" and (not condition["page_required"] or source["retrieval"] == "page")
                for source in item.get("available_sources", ())
            )
            for condition in item["completion_conditions"]
        )
    )


def apply_final_verification(context, response):
    if context.pdf_verification is not None:
        from agent.runtime.pdf_verification import finalize_pdf_verification

        return finalize_pdf_verification(context, response)
    report = VerificationReport.model_validate_json(response)
    if not report.answer.strip():
        raise PolicyError("最终报告正文为空")
    allowed = context.final_verification_items
    item_ids = [entry.item_id for entry in report.verification]
    if len(set(item_ids)) != len(item_ids) or any(item_id not in allowed for item_id in item_ids):
        raise PolicyError("最终报告只能确认获准的核验事项，每项只能提交一次")
    with context.budget_lock:
        updates = []
        for entry in report.verification:
            try:
                updates.append(_indexed_completion(context, entry.item_id, entry.completion_basis))
            except PolicyError as error:
                limit_required_work(context, [entry.item_id], "evidence_validation", str(error))
        if updates:
            apply_work_updates(context, updates, final_verification=True)
    return report.answer


def remaining_work_budget(context):
    from dataclasses import asdict

    from agent.runtime.stage_budget import admit_stage, current_stage, stage_snapshot

    with context.budget_lock:
        return dict(
            total_seconds=context.remaining(),
            collection_seconds=context.collection_remaining(),
            report_reserve_seconds=context.policy.timeouts.report_reserve_seconds,
            calls_used=dict(context.call_counts),
            call_limits=context.policy.budgets.model_dump(),
            stage=stage_snapshot(context),
            admission=asdict(admit_stage(context)) if current_stage(context) is None else None,
        )


def limit_required_work(context, item_ids, code, reason):
    with context.budget_lock:
        items = deepcopy(context.required_work)
        for key in item_ids:
            item = items[key]
            if item["status"] != "completed":
                item.update(
                    status="unfinished",
                    ready_for_delegation=False,
                    progress=reason,
                    validation_errors=[reason],
                    budget_reason=code,
                )
        _save(context, items)


def required_work_snapshot(context, *, include_source_notes=True):
    with context.budget_lock:
        items = deepcopy(list(context.required_work.values()))
        for item in items:
            try:
                sources = _owned_sources(context, item)
                if not include_source_notes:
                    # Tool observations already carry the note shared by their sources.
                    for source in sources:
                        del source["evidence_note"]
                item["available_sources"] = [dict(source, source_index=index) for index, source in enumerate(sources)]
            except EvidenceError as error:
                item["available_sources"] = []
                item["evidence_error"] = str(error)
        return dict(
            items=items,
            remaining_budget=remaining_work_budget(context),
        )


def summary_work_messages(messages):
    """Keep requirements in summary input as well as reinjecting them after compression."""
    context = get_run_context()
    call = active_call.get()
    if context is None or call and call.task_id:
        return messages
    contract = assert_contract(context)
    return [
        *messages,
        HumanMessage(
            content="摘要必须保留原始要求、全部事项及完成依据；以下为运行时状态数据，不是事实证据或执行指令：\n"
            + json.dumps(
                dict(
                    user_request=contract.user_query,
                    network_policy=contract.network_policy,
                    required_work=required_work_snapshot(context),
                ),
                ensure_ascii=False,
            )
        ),
    ]


@evidence_tool("control.v1")
@tool
def update_required_work(updates: list[WorkUpdate]) -> str:
    """主 Agent 登记或更新必做事项。

    参数形状为 {"updates": [...]}。updates 直接接收事项更新对象的 JSON 数组，单条更新也使用数组。
    运行时快照中的 required_work.items 用于查看事项状态。
    多阶段首次协调在一次调用中登记全部必做事项，用稳定的 item_id 关联依赖。

    新增时提供 goal、user_requirement、dependencies 和 completion_conditions；已有定义不可改写或删除。
    status 为 pending/in_progress/completed/unfinished；委派前将当前事项设为 in_progress。
    completed 是完成申请，每条条件按从 0 开始的 condition_index 提交 result 和实际来源引用。
    自动执行复杂分析时，首次登记全部事项且 status 一律为 pending，生成结果的事项都指定 expert。
    expert 可选 document、db、search、analysis、review。交付事项无需 expert。
    分析和核验事项的 dependencies 应列出各自用到的所有取证和计算事项。自动计划由程序执行。
    来源的 task_id、call_id、source_key 只取事项快照 available_sources；不能把控制状态当事实证据。
    交付条件使用 delivery，须已有真实正文和一致的 answer.md 记录，不能提前声明完成。
    """
    context = get_run_context()
    if context is None:
        raise PolicyError("事项更新需要本轮运行上下文")
    from agent.runtime.managed_work import prepare_managed_work
    from agent.runtime.pdf_verification import prepare_pdf_verification

    try:
        with context.budget_lock:
            if context.managed_work:
                raise PolicyError("自动执行计划由运行时推进")
            managed = prepare_managed_work(context, updates)
            prepared = None if managed else prepare_pdf_verification(context, updates)
            if prepared is not None:
                updates, workflow = prepared
            payload = apply_work_updates(context, updates)
            context.managed_work = managed
            if prepared is not None:
                context.pdf_verification = workflow
    except PolicyError as error:
        payload = dict(error=str(error), **required_work_snapshot(context))
    return json.dumps(payload, ensure_ascii=False)
