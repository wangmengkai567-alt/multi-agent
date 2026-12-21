"""Execute the PDF and web stages of a registered verification plan."""

import asyncio
import re

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage

from agent.runtime.context import get_run_context
from agent.runtime.document_work import document_progress
from agent.runtime.hooks import HookRejected
from agent.runtime.policies import BudgetExceeded, PolicyError, reserve_calls
from agent.runtime.required_work import (
    CompletionBasis,
    CompletionCondition,
    SourceReference,
    WorkUpdate,
    _owned_sources,
    active_work_item,
    apply_work_updates,
    limit_required_work,
)

DOCUMENT_HEADINGS = ("研究目标", "核心方法", "主要结论", "关键数据")
REPORT_END = "<!-- 报告结束 -->"
CHECK_HEADING = r"核验 [0-9]+ 来源 (?:无|[0-9]+(?:,[ ]*[0-9]+)*)"
REPORT_HEADING = re.compile(
    rf"^## ({'|'.join(DOCUMENT_HEADINGS)}|{CHECK_HEADING}|尚未证实的信息)[ 	]*$", re.MULTILINE
)


def pdf_report_instruction(context):
    _, search_id = context.pdf_verification
    count = len(context.required_work[search_id]["completion_conditions"])
    headings = "、".join(f"## {name}" for name in DOCUMENT_HEADINGS)
    return (
        f"直接输出 Markdown，第一行必须是 ## 研究目标。依次输出 {headings}，各节写实质正文及页码或章节。"
        f"接着逐条输出 {count} 个核验段，从 0 开始按 completion_conditions 的顺序排列。"
        "每段标题使用 `## 核验 0 来源 3,5` 的形式，核验编号逐条递增，来源序号按实际证据填写。"
        "每段写清待核验结论、实际结果、依据和范围，正文不用复写来源链接。"
        "来源序号只能引用该事项 available_sources 中 retrieval=page 的记录。"
        "本轮不允许确认该事项或某条结论缺少正文证据时，标题写 `## 核验 0 来源 无`（换成实际编号），正文说明缺口。"
        f"最后输出 ## 尚未证实的信息，写完正文后单独一行写 {REPORT_END}。"
        "每个标题下都必须有正文。遇到材料缺失时写明缺失内容。正文可直接使用引号和表格，整篇无需代码围栏。"
    )


def _report_parts(response, check_count):
    text = response.strip().replace("\r\n", "\n")
    body, end, trailing = text.rpartition("\n" + REPORT_END)
    if not end or trailing:
        raise PolicyError("PDF 报告缺少结束标记，正文可能尚未生成完整")
    parts = REPORT_HEADING.split(body)
    headings, paragraphs = parts[1::2], [part.strip() for part in parts[2::2]]
    if (
        parts[0].strip()
        or len(headings) != len(DOCUMENT_HEADINGS) + check_count + 1
        or tuple(headings[: len(DOCUMENT_HEADINGS)]) != DOCUMENT_HEADINGS
        or headings[-1] != "尚未证实的信息"
        or not all(paragraphs)
    ):
        raise PolicyError("PDF 报告缺少必备正文或逐条核验结果")
    return list(zip(headings, paragraphs, strict=True))


def finalize_pdf_verification(context, response):
    _, search_id = context.pdf_verification
    item = context.required_work[search_id]
    check_count = len(item["completion_conditions"])
    sections = _report_parts(response, check_count)
    document_sections, checks = sections[: len(DOCUMENT_HEADINGS)], sections[len(DOCUMENT_HEADINGS) : -1]
    markdown = ["# PDF 文档分析报告", "## 文档原始内容"]
    markdown.extend(f"### {title}\n\n{paragraph}" for title, paragraph in document_sections)
    markdown.append("## 外部验证结果")
    basis = []
    with context.budget_lock:
        available = _owned_sources(context, item)
        for index, (heading, result) in enumerate(checks):
            prefix = f"核验 {index} 来源 "
            if not heading.startswith(prefix):
                raise PolicyError(f"PDF 报告缺少按顺序填写的核验条件 {index}")
            sources = heading.removeprefix(prefix)
            paragraph = f"### 核验 {index + 1}\n\n{result}"
            if sources == "无":
                markdown.append(paragraph + "\n\n来源状态：缺少可确认的网页正文证据。")
                continue
            indexes = list(dict.fromkeys(int(value) for value in sources.split(",")))
            if search_id not in context.final_verification_items or any(
                n >= len(available) or available[n]["retrieval"] != "page" for n in indexes
            ):
                raise PolicyError(f"PDF 报告的核验条件 {index} 引用了未经确认的网页正文")
            chosen = [available[n] for n in indexes]
            urls = "、".join(f"<{url}>" for url in dict.fromkeys(source["url"] for source in chosen))
            markdown.append(paragraph + "\n\n来源 " + urls)
            basis.append(
                CompletionBasis(
                    condition_index=index,
                    result=result,
                    sources=[
                        SourceReference(**{key: source[key] for key in SourceReference.model_fields})
                        for source in chosen
                    ],
                )
            )
        if basis:
            apply_work_updates(
                context,
                [WorkUpdate(item_id=search_id, status="completed", completion_basis=basis)],
                final_verification=True,
            )
    markdown.append("## 尚未证实的信息\n\n" + sections[-1][1])
    return "\n\n".join(markdown)


def _required_pdf(context):
    contract = context.task_contract
    if contract is None or not contract.network_allowed or len(contract.required_uploads) != 1:
        return None
    reference = "uploads/" + contract.required_uploads[0]
    uploads = [material.reference for material in contract.materials if material.kind == "upload"]
    if reference.lower().endswith(".pdf") and uploads == [reference]:
        return reference
    return None


def prepare_pdf_verification(context, updates):
    if context.required_work or len(updates) != 3 or (reference := _required_pdf(context)) is None:
        return None
    stages = {}
    for item in updates:
        kinds = {condition.evidence_kind for condition in item.completion_conditions or ()}
        if len(kinds) != 1:
            return None
        stages[kinds.pop()] = item
    if stages.keys() != {"document", "web", "delivery"}:
        return None
    document, search, delivery = (stages[kind] for kind in ("document", "web", "delivery"))
    if (
        document.status != "in_progress"
        or document.dependencies
        or search.status != "pending"
        or search.dependencies != [document.item_id]
        or delivery.status != "pending"
        or search.item_id not in (delivery.dependencies or ())
    ):
        return None

    read_condition = CompletionCondition(
        description=f"完整读取 {reference} 并记录每批实际页段", evidence_kind="document"
    )
    delivery_conditions = [
        *delivery.completion_conditions,
        *(
            CompletionCondition(description=condition.description, evidence_kind="delivery")
            for condition in document.completion_conditions
        ),
    ]
    normalized = [
        document.model_copy(update={"completion_conditions": [read_condition]}),
        search.model_copy(
            update={
                "completion_conditions": [
                    condition.model_copy(update={"page_required": True}) for condition in search.completion_conditions
                ]
            }
        ),
        delivery.model_copy(update={"completion_conditions": delivery_conditions}),
    ]
    return normalized, (document.item_id, search.item_id)


def _start_pdf_search(context):
    document_id, search_id = context.pdf_verification
    with context.budget_lock:
        (reading,) = document_progress(context, context.required_work[document_id])
        if not reading["complete"] or not reading["sources"]:
            return None
        references = [
            SourceReference(task_id=source["task_id"], call_id=source["call_id"], source_key=source["source_key"])
            for source in reading["sources"]
        ]
        apply_work_updates(
            context,
            [
                WorkUpdate(
                    item_id=document_id,
                    status="completed",
                    completion_basis=[
                        CompletionBasis(
                            condition_index=0,
                            result=f"已读取第 1–{reading['pages']} 页，页段记录已保存。",
                            sources=references,
                        )
                    ],
                ),
                WorkUpdate(item_id=search_id, status="in_progress"),
            ],
            transition=(document_id, search_id),
        )
        return _inputs(
            "从已读 PDF 正文确定各核验条件对应的结论，按原始请求逐条读取外部资料并说明来源、口径与支持程度。\n"
            + context.task_instruction
        )


def _inputs(description):
    return {"messages": [HumanMessage(content=description)]}


def _start_pdf_read(context):
    if context.pdf_verification is None or context.report_started:
        return None
    document_id, _ = context.pdf_verification
    item = context.required_work[document_id]
    if item["status"] == "in_progress" and not item["task_ids"]:
        return _inputs(item["goal"])
    return None


class PdfVerificationMiddleware(AgentMiddleware):
    def __init__(self, document, search):
        self.document = document
        self.search = search

    def before_model(self, state, runtime):
        if get_run_context().pdf_verification is not None:
            asyncio.run(self.abefore_model(state, runtime))

    async def abefore_model(self, state, runtime):
        context = get_run_context()
        if context.pdf_verification is None or context.report_started:
            return
        for prepare, expert in ((_start_pdf_read, self.document), (_start_pdf_search, self.search)):
            inputs = prepare(context)
            if inputs is None:
                return
            try:
                reserve_calls("tool")
                await expert.ainvoke(inputs)
            except (BudgetExceeded, HookRejected) as error:
                if item_id := active_work_item(context):
                    limit_required_work(context, [item_id], "work_not_admitted", str(error))
                return
