"""Compute and review results from evidence attached to the current work item's dependencies."""

import csv
import io
import json
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import PurePosixPath
from typing import Literal

from langchain_core.tools import tool
from pydantic import Field, model_validator

from agent.runtime.context import get_run_context
from agent.runtime.evidence_protocol import evidence_tool
from agent.runtime.hooks import active_call
from agent.runtime.output import cited_urls, source_page
from agent.runtime.policies import PolicyError
from agent.runtime.required_work import SourceReference, WorkInput, _owned_sources


class Aggregate(WorkInput):
    source: SourceReference
    function: Literal["count", "sum", "mean"]
    column: str | None = None
    filters: dict[str, str] = Field(default_factory=dict)
    header_row: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def check_column(self):
        if (self.column is None) != (self.function == "count"):
            raise ValueError("sum 和 mean 必须指定列，count 直接统计满足筛选条件的行")
        return self


class ReviewFinding(WorkInput):
    claim: str = Field(min_length=1)
    verdict: Literal["支持", "反驳", "口径不可比", "证据不足"]
    reason: str = Field(min_length=1)
    sources: list[SourceReference]


def _dependency_records():
    context = get_run_context()
    call = active_call.get()
    if context is None or call is None or call.task_id is None:
        raise PolicyError("分析工具只能读取本轮委派事项的依赖证据")
    with context.budget_lock:
        context.check_active()
        row = context.task_results[call.task_id]
        item = context.required_work.get(row["work_item_id"])
        if not item or not item["dependencies"]:
            raise PolicyError("先登记并完成取证依赖，再使用分析工具")
        records = {}
        for key in item["dependencies"]:
            dependency = context.required_work[key]
            if dependency["status"] != "completed":
                raise PolicyError("依赖事项尚未通过完成校验")
            accepted = {
                (source["task_id"], source["call_id"], source["source_key"])
                for source in _owned_sources(context, dependency)
            }
            for task_id in dependency["task_ids"]:
                row = context.task_results[task_id]
                for record in row["evidence"]:
                    if not record["executed"] or record["status"] != "completed":
                        continue
                    for value in record["sources"]:
                        reference = (task_id, record["call_id"], value["key"])
                        if reference in accepted and value in row["sources"]:
                            records[reference] = (record, value)
        return records


def _resolve(records, reference):
    key = (reference.task_id, reference.call_id, reference.source_key)
    if key not in records:
        raise PolicyError("来源不属于本轮已确认的依赖事项")
    return records[key]


def _csv_rows(text, delimiter):
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    headers = next(reader, [])
    rows = list(reader)
    if not headers or "" in headers or len(set(headers)) != len(headers):
        raise PolicyError("表格表头为空或重复")
    if any(len(row) != len(headers) for row in rows):
        raise PolicyError("存在列数与表头不一致的行")
    return headers, [dict(zip(headers, row, strict=True)) for row in rows]


def _sheet_rows(record, source, header_row):
    if header_row is None:
        raise PolicyError("Excel 计算必须指定实际表头所在的行")
    selected = [
        row
        for row in record["sources"]
        if row["kind"] == "document" and row["locator"].get("sheet") == source["locator"]["sheet"]
    ]
    cells = {
        row["locator"]["row"]: {cell["cell"].rstrip("0123456789"): cell["value"] for cell in json.loads(row["content"])}
        for row in selected
    }
    header = cells.get(header_row, {})
    if not header or any(not isinstance(name, str) or not name.strip() for name in header.values()):
        raise PolicyError("选定范围内缺少有效的 Excel 表头")
    headers = list(header.values())
    if len(set(headers)) != len(headers):
        raise PolicyError("Excel 表头有重复列")
    rows = [
        {name: columns.get(letter) for letter, name in header.items()}
        for index, columns in sorted(cells.items())
        if index > header_row
    ]
    return headers, rows


def _table(record, source, header_row):
    if record["name"] == "execute_sql_query" and source["kind"] == "sql" and header_row is None:
        headers, rows = _csv_rows(source["content"], ",")
        return headers, rows, [], {"executed_sql": record["query_reference"]["query"]}
    if source["kind"] != "document":
        raise PolicyError("请引用实际 SELECT 结果或已读取的 CSV、TSV、Excel 表格")
    (uploaded,) = source["inputs"]
    suffix = PurePosixPath(uploaded["path"]).suffix.lower()
    if suffix in (".xlsx", ".xls") and "sheet" in source["locator"]:
        headers, rows = _sheet_rows(record, source, header_row)
    elif suffix in (".csv", ".tsv") and header_row is None:
        headers, rows = _csv_rows(source["content"], "\t" if suffix == ".tsv" else ",")
    else:
        raise PolicyError("输入须为已读取的 CSV、TSV 或带表头行的 Excel 范围")
    return headers, rows, [uploaded], {"file": uploaded["path"], "selection": uploaded["selection"]}


def _aggregate(records, request):
    record, source = _resolve(records, request.source)
    headers, rows, inputs, scope = _table(record, source, request.header_row)
    columns = set(request.filters) | ({request.column} if request.column else set())
    if columns - set(headers):
        raise PolicyError("筛选或计算列不在实际表头中")
    selected = [row for row in rows if all(str(row[key]) == val for key, val in request.filters.items())]
    if request.function == "count":
        value = Decimal(len(selected))
    else:
        try:
            values = [Decimal(str(row[request.column])) for row in selected]
        except InvalidOperation as error:
            raise PolicyError("计算列包含空值、公式或非数字，不能按数字汇总") from error
        if not values or not all(value.is_finite() for value in values):
            raise PolicyError("筛选结果缺少可计算的有限数字")
        value = sum(values) if request.function == "sum" else sum(values) / len(values)
    return (
        value,
        inputs,
        dict(
            **scope,
            **request.model_dump(exclude_none=True),
            available_rows=len(rows),
            selected_rows=len(selected),
            aggregate=str(value),
        ),
    )


@evidence_tool("calculation.v1")
@tool(response_format="content_and_artifact")
def calculate_metric(
    first: Aggregate,
    operation: Literal["value", "difference", "ratio", "relative_change"] = "value",
    second: Aggregate | None = None,
) -> tuple[str, dict]:
    """基于 dependency_results 中的 source_references 计算指标。CSV/TSV 及实际 SELECT 使用首行表头。
    Excel 需引用目标工作表任一已读数据行并给出实际 header_row。filters 对列值做精确匹配。
    value 仅用 first。difference 为 first-second，ratio 为 first/second，relative_change 为 (first-second)/second。
    统计范围限已返回的行，口径与样本范围随结果返回。
    """
    if (second is None) != (operation == "value"):
        raise PolicyError("单值计算只接受 first，比较计算必须提供 second")
    records = _dependency_records()
    with localcontext() as decimal_context:
        decimal_context.prec = 28
        left, inputs, scope = _aggregate(records, first)
        scopes = [scope]
        value = left
        if second is not None:
            right, right_inputs, scope = _aggregate(records, second)
            inputs.extend(entry for entry in right_inputs if entry not in inputs)
            scopes.append(scope)
            if operation in ("ratio", "relative_change") and not right:
                raise PolicyError("分母为零，无法计算比率或相对变化")
            if operation == "difference":
                value = left - right
            elif operation == "ratio":
                value = left / right
            else:
                value = (left - right) / right
    result = dict(operation=operation, result=str(value), operands=scopes)
    text = json.dumps(result, ensure_ascii=False)
    return text, dict(
        inputs=inputs,
        source_references=[scope["source"] for scope in scopes],
        calculations=[
            dict(key="metric", title="指标计算", content=text, locator={}, method=operation, parameters=result)
        ],
    )


@evidence_tool("record.v1")
@tool
def record_evidence_review(findings: list[ReviewFinding] = Field(min_length=1, max_length=20)) -> str:
    """记录对给定结论的核验意见。sources 仅引用 dependency_results 提供的 source_references。
    支持、反驳、口径不可比须附实际来源。证据不足时说明已知边界与缺失内容。工具记录的是审阅意见。
    """
    records = _dependency_records()
    for finding in findings:
        if not finding.claim.strip() or not finding.reason.strip():
            raise PolicyError("每条核验意见都需要结论与依据说明")
        if not finding.sources and finding.verdict != "证据不足":
            raise PolicyError("有结论的核验意见必须引用实际证据")
        sources = [_resolve(records, reference)[1] for reference in finding.sources]
        allowed = {source_page(source["url"]) for source in sources if source["url"]}
        if {source_page(url) for url in cited_urls(finding.claim + "\n" + finding.reason)} - allowed:
            raise PolicyError("核验意见引用了未提供的来源网址")
    return json.dumps(
        dict(kind="evidence_review", findings=[finding.model_dump() for finding in findings]), ensure_ascii=False
    )
