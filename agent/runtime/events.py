# 事件统一出口：先写入 SQLite，再通知浏览器；通知失败不改变已保存的业务结果。
"""Single persistence outlet for runtime events; delivery follows the DB commit."""

import asyncio
import logging
import re
from datetime import UTC, datetime
from threading import Lock
from types import SimpleNamespace
from uuid import uuid4

logger = logging.getLogger(__name__)
EVENT_BATCH_LIMIT = 32


class EventPersistenceError(RuntimeError):
    pass


_SECRET_ASSIGNMENT = re.compile(
    r'(?i)(api[_-]?key|access[_-]?token|token|password|secret|authorization|cookie)(\s*[:=]\s*)(?:"[^"\n]*"|\'[^\'\n]*\'|Bearer\s+[^\s,;]+|[^\s,;]+)'
)


def redact_text(value: str) -> str:
    value = _SECRET_ASSIGNMENT.sub(r"\1\2[REDACTED]", value)
    value = re.sub(r"(?i)Bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", value)
    value = re.sub(r"\bsk-[A-Za-z0-9_-]+", "[REDACTED]", value)
    return re.sub(r"(https?://)[^\s/@]+:[^\s/@]+@", r"\1[REDACTED]@", value)


# 日志中隐藏参数字符串、正文和敏感字段，并限制深度与长度，避免泄露上传材料或凭据。
def sanitize(value, *, arguments=False, depth=0):
    """Parameter strings and document bodies are omitted, not merely truncated."""
    if depth > 8:
        return "[OMITTED]"
    if isinstance(value, dict):
        result = {}
        for key, item in list(value.items())[:50]:
            key = str(key)
            sensitive = any(
                word in key.lower()
                for word in (
                    "password",
                    "secret",
                    "token",
                    "api_key",
                    "apikey",
                    "authorization",
                    "cookie",
                    "content",
                    "document",
                    "body",
                    "description",
                    "instruction",
                    "query",
                    "question",
                    "文本",
                    "内容",
                    "密钥",
                    "密码",
                )
            )
            result[redact_text(key)[:80]] = (
                "[REDACTED]" if sensitive else sanitize(item, arguments=arguments or key == "args", depth=depth + 1)
            )
        return result
    if isinstance(value, list | tuple):
        return [sanitize(item, arguments=arguments, depth=depth + 1) for item in value[:50]]
    if isinstance(value, str):
        return "[REDACTED]" if arguments else redact_text(value)[:512]
    if value is None or isinstance(value, bool | int | float):
        return value
    return "[OMITTED]"


def make_event(
    thread_id, run_id, event, message, data=None, *, actor="main", status="info", call_id=None, parent_call_id=None
):
    from agent.runtime.context import get_run_context

    context = get_run_context()
    label = context.call_labels.get(call_id) if context else None
    if context and call_id in context.original_call_ids:
        data = dict(data or {}, provider_call_id=context.original_call_ids[call_id])
    if label:
        data = dict(data or {}, task_label=label)
    return {
        "thread_id": thread_id,
        "run_id": run_id,
        "event": event,
        "call_id": call_id or str(uuid4()),
        "parent_call_id": parent_call_id,
        "actor": redact_text(actor)[:128],
        "status": status,
        "timestamp": datetime.now(UTC).isoformat(),
        "message": redact_text(message)[:512],
        "data": sanitize(data or {}),
    }


class EventSink:
    def __init__(self, store, deliver):
        self.store = store
        self.deliver = deliver
        self.loop = asyncio.get_running_loop()
        self.queue = asyncio.Queue()
        self.pending = {}
        self.failures = {}
        self.accepting = True
        self.submission_lock = Lock()
        self.worker = self.loop.create_task(self._consume(), name="event-persistence")

    def _dispatch(self, event):
        payload = dict(event, type="monitor_event")
        try:
            self.deliver(payload, event["thread_id"])
        except Exception:
            # Notification transport has no authority to change business status.
            logger.exception("Saved event delivery failed: run=%s seq=%s", event["run_id"], event["event_seq"])

    def submit(self, event):
        """Sync adapter captures immutable event data before crossing threads."""
        with self.submission_lock:
            if not self.accepting or self.loop.is_closed():
                raise EventPersistenceError("Event outlet is closed; event was not saved")
            self.loop.call_soon_threadsafe(self._enqueue, event)

    def _enqueue(self, event):
        committed = self.loop.create_future()
        self.pending[event["run_id"]] = committed
        self.queue.put_nowait((event, committed))

    # 只合并已经到达的事件，按入队顺序提交后再通知浏览器。
    async def _consume(self):
        while True:
            batch = [await self.queue.get()]
            while len(batch) < EVENT_BATCH_LIMIT and batch[-1][0] is not None and not self.queue.empty():
                batch.append(self.queue.get_nowait())
            closing = batch[-1][0] is None
            if closing:
                batch.pop()
                self.queue.task_done()
            if batch:
                await self._persist_batch(batch)
            if closing:
                return

    async def _persist_batch(self, batch):
        entries = [(event, event.pop("_subtask", None)) for event, _ in batch]
        try:
            results = await self.store.append_events(entries)
        except Exception as error:
            results = [(None, error)] * len(batch)
        for (event, committed), (saved, error) in zip(batch, results, strict=True):
            run_id = event["run_id"]
            try:
                if error is not None:
                    count, cause = self.failures.get(run_id, (0, error))
                    self.failures[run_id] = (count + 1, cause)
                    logger.error("Event was NOT saved: run=%s", run_id, exc_info=error)
                elif saved is not None:
                    self._dispatch(saved)
            finally:
                if self.pending[run_id] is committed:
                    del self.pending[run_id]
                committed.set_result(self.failures.get(run_id))
                self.queue.task_done()

    def submit_subtask(self, record, event):
        from agent.runtime.context import get_run_context
        from agent.runtime.required_work import required_work_summary

        context = get_run_context()
        if context is not None and (context.run_id, context.thread_id) == (record["run_id"], record["thread_id"]):
            event = dict(event, data=dict(event["data"], required_work=required_work_summary(context)))
        self.submit(dict(event, _subtask=dict(record)))

    async def _failure_after_flush(self, run_id):
        # 水位保存失败快照，终态清理后已在等待的调用仍能读取同一结果。
        known = self.failures.get(run_id)
        await asyncio.sleep(0)
        if run_id is None:
            await self.queue.join()
            if self.failures:
                first_cause = next(iter(self.failures.values()))[1]
                return sum(count for count, _ in self.failures.values()), first_cause
            return None
        committed = self.pending.get(run_id)
        failure = await asyncio.shield(committed) if committed else self.failures.get(run_id)
        return failure or known

    @staticmethod
    def _recording_error(run_id, failure):
        if failure is None:
            return None
        count, cause = failure
        error = EventPersistenceError(f"{count} event(s) were not saved for run {run_id or 'all'}")
        error.__cause__ = cause
        return error

    async def flush(self, run_id=None):
        if error := self._recording_error(run_id, await self._failure_after_flush(run_id)):
            raise error

    async def create(self, thread_id, query, run_id):
        event = make_event(thread_id, run_id, "run_queued", "任务已接收", actor="main", status="queued", call_id=run_id)
        record = await self.store.create(thread_id, redact_text(query), run_id=run_id, event=event)
        self._dispatch(record.pop("saved_event"))
        return record

    async def start(self, context):
        event = make_event(
            context.thread_id, context.run_id, "run_started", "任务开始执行", status="running", call_id=context.run_id
        )
        saved = await self.store.start(context.run_id, event=event)
        if saved:
            self._dispatch(saved)
        return bool(saved)

    async def finish(self, context, status, *, answer=None, error=None):
        failure = await self._failure_after_flush(context.run_id)
        recording_error = self._recording_error(context.run_id, failure)
        # 等待事件落库期间也可能发生取消，发布完成结果前必须再次核对停止状态。
        if status == "completed":
            status = getattr(context, "stop_status", None) or status
            if status != "completed":
                error = error or f"Run ended before final delivery: {status}"
        if status != "completed":
            answer = None
        answer = redact_text(answer) if answer is not None else None
        error = redact_text(error) if error is not None else None
        kind = "task_result" if status == "completed" else "error" if status == "failed" else f"run_{status}"
        data = {"result": answer} if status == "completed" else {"error": error}
        from agent.runtime.completion import completion_snapshot

        data["completion"] = completion_snapshot(context, status, terminal_reason=error)
        data["required_work"] = data["completion"]["required_work"]
        data["coverage"] = getattr(context, "coverage", "unknown")
        if hasattr(context, "call_counts"):
            data["call_counts"] = dict(context.call_counts)
        hook_failures = getattr(context, "hook_failures", [])
        if recording_error or hook_failures:
            data.update(
                recording_status="incomplete",
                recording_errors=sanitize([str(recording_error)] if recording_error else hook_failures),
            )
        event = make_event(
            context.thread_id,
            context.run_id,
            kind,
            "任务部分完成"
            if status == "completed" and data["completion"]["coverage"] == "partial"
            else "任务执行完成"
            if status == "completed"
            else "任务执行结束",
            status=status,
            call_id=context.run_id,
        )
        # 最终答复和错误是需完整保存的业务输出，此处使用已脱敏正文，保留完整交付内容。
        event["data"] = data
        saved = await self.store.finish(
            context.run_id,
            status,
            answer=answer,
            error=error,
            event=event,
            coverage=getattr(context, "coverage", "unknown"),
        )
        if saved:
            if failure is not None and self.failures.get(context.run_id) is failure:
                del self.failures[context.run_id]
            self._dispatch(saved)
        if recording_error:
            raise recording_error
        return bool(saved)

    async def interrupt_active(self, reason):
        for active in await self.store.list_active():
            record = await self.store.get(active["run_id"])
            context = SimpleNamespace(**record)
            await self.finish(context, "interrupted", error=reason)

    async def close(self):
        with self.submission_lock:
            if not self.accepting:
                return
            self.accepting = False
        try:
            await self.flush()
        finally:
            self.queue.put_nowait((None, None))
            await self.worker
