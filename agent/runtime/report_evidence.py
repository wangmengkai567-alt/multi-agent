"""Project accepted evidence into the report's authenticated evidence panel."""

import json

REPORT_EVIDENCE_PATH = "results/report-evidence.json"
EXCERPT_LENGTH = 500


def _reference_key(reference):
    return reference["task_id"], reference["call_id"], reference["source_key"]


def _accepted_sources(rows):
    for row in rows:
        accepted = {}
        for source in row["sources"]:
            accepted.setdefault(source["key"], []).append(source)
        for record in row["evidence"]:
            if record["executed"] and record["status"] == "completed":
                for source in record["sources"]:
                    if source in accepted.get(source["key"], ()):
                        yield (row["call_id"], record["call_id"], source["key"]), record, source


def report_evidence(context, items, answer_digest):
    # finalize_answer has already validated these owned records.
    accepted = {key: (record, source) for key, record, source in _accepted_sources(context.task_results.values())}
    numbers, sources, checks, findings = {}, [], [], []

    def publish(key):
        if key in numbers:
            return numbers[key]
        record, source = accepted[key]
        index = len(sources)
        numbers[key] = index
        content = source["content"]
        entry = dict(
            kind=source["kind"],
            title=source["title"],
            url=source["url"],
            retrieval=source["retrieval"],
            locator=source["locator"],
            files=list(dict.fromkeys(value["path"] for value in source["inputs"])),
            excerpt=content[:EXCERPT_LENGTH],
            excerpt_truncated=len(content) > EXCERPT_LENGTH,
            query=record["query_reference"].get("query"),
        )
        sources.append(entry)
        if record["name"] == "calculate_metric":
            metric = source["provenance"]["parameters"]
            entry["metric"] = dict(
                operation=metric["operation"],
                result=metric["result"],
                operands=[
                    {
                        key: operand[key]
                        for key in ("column", "function", "filters", "available_rows", "selected_rows", "aggregate")
                        if key in operand
                    }
                    for operand in metric["operands"]
                ],
            )
            entry["inputs"] = [publish(_reference_key(value)) for value in source["provenance"]["source_references"]]
        return index

    for item in items.values():
        if item["status"] != "completed":
            continue
        for basis in item["completion_basis"]:
            if basis["sources"]:
                checks.append(
                    dict(
                        label=item["completion_conditions"][basis["condition_index"]]["description"],
                        result=basis["result"],
                        sources=[publish(_reference_key(value)) for value in basis["sources"]],
                    )
                )

    for _, (record, source) in accepted.items():
        if record["name"] == "record_evidence_review":
            for finding in json.loads(source["content"])["findings"]:
                findings.append(
                    dict(
                        claim=finding["claim"],
                        verdict=finding["verdict"],
                        reason=finding["reason"],
                        sources=[publish(_reference_key(value)) for value in finding["sources"]],
                    )
                )

    # Include one entry for each acquisition even when the report did not register completion conditions.
    acquisitions = {(task_id, call_id) for task_id, call_id, _ in numbers}
    for key, (record, _) in accepted.items():
        if key[:2] not in acquisitions and record["name"] != "record_evidence_review":
            publish(key)
            acquisitions.add(key[:2])
    return dict(
        run_id=context.run_id,
        answer_digest=answer_digest,
        checks=checks,
        findings=findings,
        sources=sources,
    )
