# 交付流程：累计实际读取范围，核对分工和来源要求，最终原子保存用户看到的正文。
"""Track actual upload reads and deliver exactly the final user-visible answer."""

import json
from hashlib import sha256

from langchain_core.messages import ToolMessage
from langgraph.types import Command

from agent.runtime.context import get_run_context
from agent.runtime.events import redact_text
from agent.runtime.output import cited_urls, source_page
from utils.secure_paths import confined_path, resolve_run_path


def _range_covered(extent, ranges):
    """Check a rectangle union by row boundaries, without enumerating empty cells."""
    top, bottom, left, right = extent
    if bottom < top or right < left:
        return True
    clipped = [
        (max(top, a), min(bottom, b), max(left, c), min(right, d))
        for a, b, c, d in ranges
        if a <= bottom and b >= top and c <= right and d >= left
    ]
    # 将行坐标按读取区间边界切成条带，再合并每条带的列区间，判断整块区域是否无缺口。
    boundaries = sorted({top, bottom + 1, *(r for a, b, _, _ in clipped for r in (a, b + 1))})
    for start, end in zip(boundaries, boundaries[1:], strict=False):
        cursor = left
        for col_start, col_end in sorted((c, d) for a, b, c, d in clipped if a <= start and b >= end - 1):
            if col_start > cursor:
                return False
            cursor = max(cursor, col_end + 1)
        if cursor <= right:
            return False
    return True


def _document_read_complete(context, file, digest, artifact):
    from agent.runtime.evidence_protocol import DocumentArtifact, validate_input

    data = DocumentArtifact.model_validate(artifact)
    source = validate_input(data.document, context)
    if source.path != file.relative_to(context.work_dir.resolve()).as_posix() or source.sha256 != digest:
        raise ValueError("Document read does not match the current upload")
    coverage = data.coverage
    if coverage.scope == "catalog" or coverage.full_missing:
        return False
    if not coverage.extents:
        return coverage.complete and not coverage.missing
    with context.budget_lock:
        key = str(file)
        # 同一文件快照的分次读取可以累计；文件摘要变化后必须重新计算覆盖范围。
        state = context.document_coverage.get(key)
        if state is None or state["sha256"] != digest:
            state = dict(sha256=digest, parser=source.parser, extents=coverage.extents, ranges={}, missing=[])
            context.document_coverage[key] = state
        if state["extents"] != coverage.extents or state["parser"] != source.parser:
            raise ValueError("Document coverage metadata changed for the same input snapshot")
        state["missing"] = sorted(set(state["missing"]) | set(coverage.missing))
        for target, bounds in coverage.read_ranges.items():
            ranges = state["ranges"].setdefault(target, [])
            if bounds not in ranges:
                ranges.append(bounds)
        return not state["missing"] and all(
            _range_covered(extent, state["ranges"].get(target, [])) for target, extent in state["extents"].items()
        )


def after_tool_workflow(call):
    context = get_run_context()
    if context is None or not call.executed or call.status != "completed":
        return
    messages = [call.result] if isinstance(call.result, ToolMessage) else []
    if isinstance(call.result, Command) and isinstance(call.result.update, dict):
        messages = call.result.update.get("messages", [])
    if isinstance(messages, ToolMessage):
        messages = [messages]
    if not any(isinstance(m, ToolMessage) and m.content and not str(m.content).startswith("Error") for m in messages):
        return
    name = call.actor.rsplit(":", 1)[-1]
    if name in ("read_file", "read_file_content", "read_document"):
        value = call.args.get("file_path" if name == "read_file" else "filename")
        file = resolve_run_path(value, virtual=name == "read_file")
        if not file.is_relative_to((context.work_dir / "uploads").resolve()) or not file.is_file():
            return
        raw = file.read_bytes()
        digest = sha256(raw).hexdigest()
        if name in ("read_document", "read_file_content"):
            if name == "read_document":
                artifacts = [m.artifact for m in messages if isinstance(m, ToolMessage) and m.artifact is not None]
                if len(artifacts) != 1:
                    return
                complete = _document_read_complete(context, file, digest, artifacts[0])
                if not complete:
                    return
            elif file.suffix.lower() in (".docx", ".pdf", ".xlsx", ".xls"):
                return  # Inspection is not the document expert's located evidence.
        if name == "read_file":
            try:
                total = len(raw.decode("utf-8").splitlines())
            except UnicodeError:
                return
            offset, limit = call.args.get("offset", 0), call.args.get("limit", 2000)
            with context.budget_lock:
                coverage = context.upload_coverage.setdefault((str(file), digest), set())
                coverage.update(range(max(0, offset), min(total, offset + limit)))
                if len(coverage) != total or not total:
                    return
        with context.budget_lock:
            context.upload_reads[str(file)] = digest


def required_sources(context):
    return set(context.required_sources) | ({"db", "search"} if context.business_mode == "internal_external" else set())


async def finalize_answer(context, answer):
    from agent.runtime.checkpoints import write_json
    from agent.runtime.completion import validate_delivery
    from agent.runtime.contracts import assert_contract
    from agent.runtime.required_work import (
        apply_final_verification,
        confirm_required_work_delivery,
        review_required_work,
    )

    context.check_active()
    assert_contract(context)
    if not isinstance(answer, str) or not answer.strip():
        raise ValueError("Final answer must not be empty")
    if context.final_verification_items or context.pdf_verification is not None:
        answer = apply_final_verification(context, answer)

    from agent.results import current_unfinished_reasons, delegation_payload
    from agent.runtime.report_evidence import REPORT_EVIDENCE_PATH, report_evidence

    review = review_required_work(context, delivery_pending=True)
    rows = list(context.task_results.values())
    handoffs = [(row, delegation_payload(row)) for row in rows]
    observed = [(row, payload) for row, payload in handoffs if payload["observations"]]
    successes = [row for row in rows if row["status"] == "completed"]
    failures = [row for row in rows if row["status"] != "completed"]
    obtained = {context.expert_contract[row["target"]]["execution"]["source_kind"] for row, _ in observed}
    missing = sorted(required_sources(context) - obtained)
    unread = []
    for name in context.required_uploads:
        file = confined_path("uploads/" + name, context.work_dir)
        if not file.is_file() or context.upload_reads.get(str(file)) != sha256(file.read_bytes()).hexdigest():
            unread.append(name)
    # 成功工具证据可以支撑部分报告；既无分工结果也无有效证据时仍拒绝交付。
    investigation = (
        rows
        or context.task_rejections
        or missing
        or unread
        or any(
            condition["evidence_kind"] != "delivery"
            for item in review["items"].values()
            for condition in item.get("completion_conditions", [])
        )
        or (context.collection_timed_out and context.task_contract.materials)
    )
    if investigation and not successes and not observed:
        raise RuntimeError("本轮调查未取得有效分工结果，不能生成调查结论或成功文件；详见来源要求和子任务错误记录")
    allowed = set(cited_urls(context.user_query))
    for _, payload in observed:
        for source in payload["sources"]:
            if source["url"]:
                allowed.add(source["url"])
        for observation in payload["observations"]:
            allowed.update(cited_urls(observation["content"]))
    if context.input_text:
        allowed.update(cited_urls(context.input_text))
    cited_pages = {source_page(url) for url in cited_urls(answer, skip_unverified_mentions=True)}
    if cited_pages - {source_page(url) for url in allowed}:
        raise ValueError("最终答复包含实际输入和工具结果中不存在的来源 URL")
    # 分工失败、缺少必需来源或材料未读全时，保留有效结果并在正文中明确标注部分完成。
    notices = []
    if context.collection_timed_out and (review["unfinished"] or failures or missing or unread):
        notices.append("取证阶段已达到时限；本报告仅依据截止前实际取得的证据，未完成的核验保留为未知。")
    for row, reasons in current_unfinished_reasons(rows):
        if reasons:
            notices.append(row["display_name"] + "的未完成事项：" + "；".join(reasons))
    if failures:
        notices.append(
            "未完成的分工："
            + "；".join(row["display_name"] + "（" + (row["error"] or row["status"]) + "）" for row in failures)
        )
    if context.task_rejections:
        notices.append("被拒绝的分工：" + "；".join(context.task_rejections))
    if missing:
        notices.append("尚未取得结果的必需来源：" + "、".join(missing))
    if unread:
        notices.append("尚未完整读取的必需文件：" + "、".join(unread))
    for item in review["unfinished"]:
        notices.append(
            "未完成的必做事项："
            + item["goal"]
            + "；对应要求："
            + item["user_requirement"]
            + "；"
            + "；".join(item["reasons"])
        )
    if review["unfinished"]:
        notices.append("上述要求尚未满足；相关分析仅限于实际取得的结果，不能视为已完成这些步骤或已证实相关结论。")
    if notices:
        answer += "\n\n【部分完成】\n\n" + "\n\n".join(notices)
    limitations = [
        row["display_name"]
        + "的读取或执行限制："
        + "；".join(dict.fromkeys(item["reason"] for item in row["limitations"]))
        for row in rows
        if row["limitations"]
    ]
    if limitations:
        answer += "\n\n【读取与执行限制】\n\n" + "\n\n".join(limitations)
    # 文件与返回正文使用同一份脱敏后的 UTF-8/CRLF 字节内容，便于核对交付一致性。
    answer = redact_text(answer).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    if not answer.strip():
        raise ValueError("Final answer must not be empty")
    raw = answer.encode("utf-8")
    context.work_dir.mkdir(parents=True, exist_ok=True)
    path = confined_path("answer.md", context.work_dir)
    temporary = confined_path(".answer.tmp", context.work_dir)
    try:
        # 先写临时文件；持锁确认任务仍有效后再替换正式文件，避免发布半写入或迟到正文。
        with temporary.open("xb") as stream:
            stream.write(raw)
        with context.budget_lock:
            context.check_active()
            temporary.replace(path)
            digest = sha256(raw).hexdigest()
            context.delivery_draft = dict(
                delivered_content_digest=digest,
                artifact=dict(
                    kind="markdown", path="answer.md", status="completed", content_digest=digest, file_digest=digest
                ),
            )
            committed = confirm_required_work_delivery(context, answer)
            if committed["unfinished"] != review["unfinished"]:
                raise RuntimeError("保存后事项核对与正文的未完成说明不一致，不能发布成功交付")
            if observed:
                write_json(
                    confined_path(REPORT_EVIDENCE_PATH, context.work_dir),
                    report_evidence(context, committed["items"], digest),
                )
            from agent.runtime.evidence_protocol import fingerprint

            context.coverage = "partial" if notices else "complete"
            context.delivery_draft.update(
                coverage=context.coverage,
                required_work_digest=fingerprint(context.required_work),
            )
    finally:
        temporary.unlink(missing_ok=True)
    validate_delivery(context, answer)
    return answer


def instruction(context):
    return "\n【本轮输入与权限】" + json.dumps(
        dict(
            network_policy=context.network_policy,
            required_sources=sorted(required_sources(context)),
            required_uploads=list(context.required_uploads),
            input_text_reference="input_text" if context.input_text is not None else None,
            rule="按任务需要逐个委派；成功结果与失败分工分别说明。缺失资料不得编造。",
        ),
        ensure_ascii=False,
    )
