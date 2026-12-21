# 运行存储层：用事务维护运行状态和事件，所有资源读取都受持久所有者约束。
"""Versioned SQLite run records with atomic admission and terminal transitions."""

import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import aiosqlite

from api.security import MIGRATION_REQUIRED
from api.security_schema import RUN_SCHEMA, identity
from utils.secure_paths import validate_identifier

ACTIVE = ("queued", "running")
TERMINAL = ("completed", "failed", "cancelled", "interrupted", "timed_out")


def _now():
    return datetime.now(UTC).isoformat()


class RunConflict(Exception):
    def __init__(self, run_id):
        self.run_id = run_id
        super().__init__(f"Session already has active run {run_id}")


class RunStore:
    def __init__(self, connection):
        self.connection = connection
        self._lock = asyncio.Lock()
        self.owner_id = None
        self.migration_id = None

    @classmethod
    async def open(cls, path: Path):
        if not path.is_file():
            raise RuntimeError(MIGRATION_REQUIRED)
        connection = await aiosqlite.connect(path)
        connection.row_factory = aiosqlite.Row
        store = cls(connection)
        try:
            record = await identity(connection, RUN_SCHEMA)
            store.owner_id, store.migration_id = record["owner_id"], record["migration_id"]
            await connection.execute("PRAGMA foreign_keys=ON")
            await store.verify_ownership()
        except BaseException:
            await connection.close()
            raise
        return store

    async def verify_ownership(self):
        async with self._lock:
            async with self.connection.execute(
                "SELECT COUNT(*) FROM runs r LEFT JOIN threads t ON t.thread_id=r.thread_id WHERE t.owner_id IS NULL OR t.owner_id!=? OR r.workspace IS NULL",
                (self.owner_id,),
            ) as cursor:
                if (await cursor.fetchone())[0]:
                    raise RuntimeError("Run ownership/workspace migration is incomplete")
            async with self.connection.execute(
                "SELECT COUNT(*) FROM threads WHERE owner_id!=?", (self.owner_id,)
            ) as cursor:
                if (await cursor.fetchone())[0]:
                    raise RuntimeError("Thread owner does not match the persistent identity")
            for table in ("events", "subtasks", "results"):
                async with self.connection.execute(
                    f"SELECT COUNT(*) FROM {table} c LEFT JOIN runs r ON r.run_id=c.run_id WHERE r.run_id IS NULL OR c.thread_id!=r.thread_id"
                ) as cursor:
                    if (await cursor.fetchone())[0]:
                        raise RuntimeError(f"{table} parent ownership is inconsistent")

    async def _migrate_legacy(self):
        async with self._lock:
            async with self.connection.execute("PRAGMA user_version") as cursor:
                version = (await cursor.fetchone())[0]
            if version not in (0, 1, 2, 3, 4, 5, 6, 7):
                raise RuntimeError(f"Unsupported run database schema version: {version}")
            if version == 0:
                try:
                    await self.connection.executescript("""
                        BEGIN IMMEDIATE;
                        CREATE TABLE runs (
                            run_id TEXT PRIMARY KEY,
                            thread_id TEXT NOT NULL,
                            question TEXT NOT NULL,
                            status TEXT NOT NULL CHECK(status IN
                                ('queued','running','completed','failed','cancelled','interrupted')),
                            answer TEXT,
                            error TEXT,
                            created_at TEXT NOT NULL,
                            ended_at TEXT,
                            CHECK((status IN ('queued','running') AND ended_at IS NULL)
                                OR (status NOT IN ('queued','running') AND ended_at IS NOT NULL))
                        );
                        CREATE UNIQUE INDEX one_active_run_per_thread
                            ON runs(thread_id) WHERE status IN ('queued','running');
                        PRAGMA user_version = 1;
                        COMMIT;
                    """)
                except BaseException:
                    await self.connection.rollback()
                    raise

            if version < 2:
                try:
                    await self.connection.executescript("""
                        BEGIN IMMEDIATE;
                        CREATE TABLE events (
                            run_id TEXT NOT NULL REFERENCES runs(run_id),
                            event_seq INTEGER NOT NULL,
                            thread_id TEXT NOT NULL,
                            event TEXT NOT NULL,
                            call_id TEXT NOT NULL,
                            parent_call_id TEXT,
                            actor TEXT NOT NULL,
                            status TEXT NOT NULL,
                            timestamp TEXT NOT NULL,
                            message TEXT NOT NULL,
                            data TEXT NOT NULL,
                            PRIMARY KEY(run_id,event_seq)
                        );
                        PRAGMA user_version = 2;
                        COMMIT;
                    """)
                except BaseException:
                    await self.connection.rollback()
                    raise

            if version < 3:
                try:
                    await self.connection.executescript("""
                        BEGIN IMMEDIATE;
                        CREATE TABLE subtasks (
                            call_id TEXT PRIMARY KEY,
                            run_id TEXT NOT NULL REFERENCES runs(run_id),
                            thread_id TEXT NOT NULL,
                            request_call_id TEXT,
                            target TEXT NOT NULL,
                            display_name TEXT NOT NULL,
                            description TEXT NOT NULL,
                            description_length INTEGER NOT NULL,
                            description_sha256 TEXT NOT NULL,
                            status TEXT NOT NULL CHECK(status IN
                                ('queued','running','completed','failed','rejected','cancelled','interrupted')),
                            deadline TEXT,
                            created_at TEXT NOT NULL,
                            ended_at TEXT,
                            result TEXT,
                            error TEXT,
                            check_status TEXT NOT NULL,
                            CHECK((status IN ('queued','running') AND ended_at IS NULL)
                                OR (status NOT IN ('queued','running') AND ended_at IS NOT NULL))
                        );
                        CREATE INDEX subtasks_by_run ON subtasks(run_id,created_at);
                        PRAGMA user_version = 3;
                        COMMIT;
                    """)
                except BaseException:
                    await self.connection.rollback()
                    raise

            if version < 4:
                # Preserve the original schema for explicit historical migrations.
                try:
                    await self.connection.executescript("""
                        BEGIN IMMEDIATE;
                        CREATE TABLE results (
                            result_id TEXT PRIMARY KEY,
                            run_id TEXT NOT NULL REFERENCES runs(run_id),
                            thread_id TEXT NOT NULL,
                            call_id TEXT NOT NULL REFERENCES subtasks(call_id),
                            attempt INTEGER NOT NULL CHECK(attempt >= 0),
                            source TEXT NOT NULL CHECK(source IN ('db','knowledge','search')),
                            created_at TEXT NOT NULL,
                            query_object TEXT NOT NULL,
                            time_range TEXT NOT NULL,
                            statistical_scope TEXT NOT NULL,
                            raw_text TEXT,
                            raw_path TEXT,
                            raw_sha256 TEXT NOT NULL,
                            summary TEXT,
                            check_status TEXT NOT NULL,
                            review TEXT NOT NULL,
                            published INTEGER NOT NULL CHECK(published IN (0,1)),
                            UNIQUE(call_id,attempt),
                            CHECK((raw_text IS NULL) != (raw_path IS NULL)),
                            CHECK(published=0 OR (check_status='passed' AND summary IS NOT NULL))
                        );
                        CREATE INDEX results_by_run ON results(run_id,source,created_at);
                        PRAGMA user_version = 4;
                        COMMIT;
                    """)
                except BaseException:
                    await self.connection.rollback()
                    raise

            if version < 5:
                try:
                    await self.connection.executescript("""
                        BEGIN IMMEDIATE;
                        CREATE TABLE runs_v5 (
                            run_id TEXT PRIMARY KEY,
                            thread_id TEXT NOT NULL,
                            question TEXT NOT NULL,
                            status TEXT NOT NULL CHECK(status IN
                                ('queued','running','completed','failed','cancelled','interrupted','timed_out')),
                            answer TEXT,
                            error TEXT,
                            created_at TEXT NOT NULL,
                            ended_at TEXT,
                            CHECK((status IN ('queued','running') AND ended_at IS NULL)
                                OR (status NOT IN ('queued','running') AND ended_at IS NOT NULL))
                        );
                        INSERT INTO runs_v5 (run_id,thread_id,question,status,answer,error,created_at,ended_at)
                            SELECT run_id,thread_id,question,status,answer,error,created_at,ended_at FROM runs;
                        DROP TABLE runs;
                        ALTER TABLE runs_v5 RENAME TO runs;
                        CREATE UNIQUE INDEX one_active_run_per_thread
                            ON runs(thread_id) WHERE status IN ('queued','running');
                        PRAGMA user_version = 5;
                        COMMIT;
                    """)
                except BaseException:
                    await self.connection.rollback()
                    raise

            if version < 6:
                await self._migrate_v6()
            if version < 7:
                await self._migrate_v7()
            await self.connection.execute("PRAGMA foreign_keys=ON")

    async def _migrate_v6(self):
        from api.legacy_schema import PRE_REVIEW, constraints_sql

        try:
            await self.connection.execute("BEGIN IMMEDIATE")
            await self.connection.execute(
                "ALTER TABLE runs ADD COLUMN coverage TEXT NOT NULL DEFAULT 'unknown' CHECK(coverage IN ('complete','partial','unknown'))"
            )
            async with self.connection.execute(
                "SELECT sql FROM sqlite_schema WHERE type='index' AND tbl_name='results' AND sql IS NOT NULL"
            ) as cursor:
                indexes = [r[0] for r in await cursor.fetchall()]
            await self.connection.execute(
                """CREATE TABLE results_v6 (
                result_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id),
                thread_id TEXT NOT NULL, call_id TEXT NOT NULL REFERENCES subtasks(call_id),
                attempt INTEGER NOT NULL CHECK(attempt>=0), source TEXT NOT NULL CHECK(source IN ('db','knowledge','search')),
                created_at TEXT NOT NULL, query_object TEXT NOT NULL, time_range TEXT NOT NULL,
                statistical_scope TEXT NOT NULL, raw_text TEXT, raw_path TEXT, raw_sha256 TEXT NOT NULL,
                summary TEXT, check_status TEXT NOT NULL, review TEXT NOT NULL,
                published INTEGER NOT NULL CHECK(published IN (0,1)), judged INTEGER NOT NULL DEFAULT 0,
                facts_status TEXT CHECK(facts_status IN ('all_passed','some_passed','none_passed')),
                coverage_status TEXT CHECK(coverage_status IN ('covered','missing','unknown')),
                UNIQUE(call_id,attempt), CHECK((raw_text IS NULL)!=(raw_path IS NULL)), """
                + constraints_sql()
                + ")"
            )
            async with self.connection.execute("SELECT * FROM results") as cursor:
                originals = [dict(r) for r in await cursor.fetchall()]
            for row in originals:
                review = json.loads(row["review"])
                review["migration_origin"] = {key: row[key] for key in ("check_status", "summary", "published")}
                row.update(
                    judged=0,
                    facts_status=None,
                    coverage_status=None,
                    summary=None,
                    published=0,
                    check_status=row["check_status"] if row["check_status"] in PRE_REVIEW else "not_checked",
                    review=json.dumps(review, ensure_ascii=False),
                )
                columns = list(row)
                await self.connection.execute(
                    "INSERT INTO results_v6 ("
                    + ",".join(columns)
                    + ") VALUES ("
                    + ",".join("?" for _ in columns)
                    + ")",
                    [row[k] for k in columns],
                )
            await self.connection.execute("DROP TABLE results")
            await self.connection.execute("ALTER TABLE results_v6 RENAME TO results")
            for statement in indexes:
                await self.connection.execute(statement)
            await self.connection.execute(
                "ALTER TABLE subtasks ADD COLUMN current_result_id TEXT REFERENCES results(result_id)"
            )
            await self.connection.execute("""UPDATE subtasks SET current_result_id=(SELECT r.result_id FROM results r
                WHERE r.call_id=subtasks.call_id ORDER BY r.attempt DESC LIMIT 1)""")
            async with self.connection.execute(
                "SELECT run_id,event_seq,data FROM events WHERE event='answer_validation' ORDER BY run_id,event_seq"
            ) as cursor:
                last = {}
                for row in await cursor.fetchall():
                    last[row["run_id"]] = json.loads(row["data"])
            for run_id, event in last.items():
                coverage = (
                    event.get("answer_kind") if event.get("answer_kind") in ("complete", "partial") else "unknown"
                )
                await self.connection.execute("UPDATE runs SET coverage=? WHERE run_id=?", (coverage, run_id))
            async with self.connection.execute("PRAGMA foreign_key_check") as cursor:
                if await cursor.fetchone():
                    raise ValueError("Migration foreign key integrity failed")
            await self.connection.execute("PRAGMA user_version=6")
            await self.connection.commit()
        except BaseException:
            await self.connection.rollback()
            raise

    async def _migrate_v7(self):
        """Allow registered producer IDs; preserve rows, indexes and ownership constraints."""
        try:
            await self.connection.execute("BEGIN IMMEDIATE")
            async with self.connection.execute(
                "SELECT sql FROM sqlite_schema WHERE type='table' AND name='results'"
            ) as cursor:
                original = (await cursor.fetchone())[0]
            async with self.connection.execute(
                "SELECT sql FROM sqlite_schema WHERE type='index' AND tbl_name='results' AND sql IS NOT NULL"
            ) as cursor:
                indexes = [r[0] for r in await cursor.fetchall()]
            enum = "CHECK(source IN ('db','knowledge','search'))"
            if original.count(enum) != 1:
                raise ValueError("Unexpected version-six result schema")
            definition, replacements = re.subn(
                r'^CREATE TABLE ["\']?results["\']?', "CREATE TABLE results_v7", original, count=1
            )
            if replacements != 1:
                raise ValueError("Unexpected result table declaration")
            definition = definition.replace(enum, "")
            await self.connection.execute(definition)
            await self.connection.execute("INSERT INTO results_v7 SELECT * FROM results")
            await self.connection.execute("DROP TABLE results")
            await self.connection.execute("ALTER TABLE results_v7 RENAME TO results")
            for statement in indexes:
                await self.connection.execute(statement)
            async with self.connection.execute("PRAGMA foreign_key_check") as cursor:
                if await cursor.fetchone():
                    raise ValueError("Expert result migration violates foreign key integrity")
            await self.connection.execute("PRAGMA user_version=7")
            await self.connection.commit()
        except BaseException:
            await self.connection.rollback()
            raise

    @staticmethod
    def _decode_result(row):
        if row is None:
            return None
        record = dict(row)
        for key in ("statistical_scope", "review"):
            record[key] = json.loads(record[key])
        record["published"] = bool(record["published"])
        return record

    async def _historical_results(self, run_id):
        """Read preserved legacy rows for history; never publish or resume them."""
        if await self._get(run_id) is None:
            return []
        async with self.connection.execute(
            "SELECT * FROM results WHERE run_id=? ORDER BY created_at,result_id", (run_id,)
        ) as cursor:
            return [self._decode_result(row) for row in await cursor.fetchall()]

    async def _list_subtasks(self, run_id):
        if await self._get(run_id) is None:
            return []
        async with self.connection.execute(
            "SELECT * FROM subtasks WHERE run_id=? ORDER BY created_at,call_id", (run_id,)
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def list_subtasks(self, run_id):
        async with self._lock:
            return await self._list_subtasks(run_id)

    # 子任务状态与对应事件同事务提交，避免页面收到状态变化但数据库没有相应记录。
    async def _record_subtask(self, record, event):
        """Update the lifecycle row and add its event in the caller's transaction."""
        run = await self._get(record["run_id"])
        if run is None or run["thread_id"] != record["thread_id"]:
            raise ValueError("Subtask does not belong to the run/session")
        if (
            event["run_id"] != record["run_id"]
            or event["call_id"] != record["call_id"]
            or event["thread_id"] != record["thread_id"]
        ):
            raise ValueError("Subtask event identity mismatch")
        async with self.connection.execute("SELECT * FROM subtasks WHERE call_id=?", (record["call_id"],)) as cursor:
            existing = await cursor.fetchone()
        if existing and any(
            existing[key] != record[key]
            for key in ("run_id", "thread_id", "target", "request_call_id", "description_sha256", "deadline")
        ):
            raise ValueError("Subtask identity cannot be changed")
        if existing and existing["status"] not in ACTIVE:
            return None
        if run["status"] not in ACTIVE:
            if not existing:
                return None
            record = dict(
                record,
                status="cancelled" if run["status"] == "cancelled" else "interrupted",
                result=None,
                error="Parent run has already ended",
                ended_at=_now(),
            )
            event = dict(
                event,
                status=record["status"],
                event=f"subagent_{record['status']}",
                message="主任务已结束，子任务不再发布结果",
            )
        if existing is None:
            if record["status"] != "queued":
                raise ValueError("Subtask must be queued before execution")
            # The historical schema requires this inert column; it is not runtime state.
            record = dict(record, check_status="not_checked")
            columns = tuple(record)
            await self.connection.execute(
                "INSERT INTO subtasks (" + ",".join(columns) + ") VALUES (" + ",".join("?" for _ in columns) + ")",
                tuple(record[column] for column in columns),
            )
        else:
            if record["status"] == "queued" or (existing["status"] == "queued" and record["status"] == "completed"):
                raise ValueError("Invalid subtask state transition")
            await self.connection.execute(
                "UPDATE subtasks SET status=?,result=?,error=?,ended_at=? WHERE call_id=?",
                (
                    record["status"],
                    record["result"],
                    record["error"],
                    record["ended_at"],
                    record["call_id"],
                ),
            )
        return await self._append_event(event)

    # 在调用方持锁的事务内分配每轮递增序号，用于浏览器按游标回放和去重。
    async def _append_event(self, event):
        record = await self._get(event["run_id"])
        if record is None or record["thread_id"] != event["thread_id"]:
            raise ValueError("Event does not belong to an existing run/session")
        async with self.connection.execute(
            "SELECT COALESCE(MAX(event_seq),0)+1 FROM events WHERE run_id=?", (event["run_id"],)
        ) as cursor:
            seq = (await cursor.fetchone())[0]
        saved = dict(event, event_seq=seq)
        await self.connection.execute(
            """INSERT INTO events
               (run_id,event_seq,thread_id,event,call_id,parent_call_id,actor,status,timestamp,message,data)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                saved["run_id"],
                seq,
                saved["thread_id"],
                saved["event"],
                saved["call_id"],
                saved["parent_call_id"],
                saved["actor"],
                saved["status"],
                saved["timestamp"],
                saved["message"],
                json.dumps(saved["data"], ensure_ascii=False),
            ),
        )
        return saved

    async def append_events(self, entries):
        """Commit a FIFO batch and return each saved event or its rejection."""
        results = []
        async with self._lock:
            try:
                await self.connection.execute("BEGIN IMMEDIATE")
                for event, subtask in entries:
                    # Isolate a rejected entry without committing the surrounding batch.
                    await self.connection.execute("SAVEPOINT pending_event")
                    try:
                        saved = (
                            await self._append_event(event)
                            if subtask is None
                            else await self._record_subtask(subtask, event)
                        )
                    except Exception as error:
                        await self.connection.execute("ROLLBACK TO pending_event")
                        results.append((None, error))
                    else:
                        results.append((saved, None))
                    await self.connection.execute("RELEASE pending_event")
                await self.connection.commit()
            except BaseException:
                await self.connection.rollback()
                raise
        return results

    async def append_event(self, event):
        ((saved, error),) = await self.append_events([(event, None)])
        if error is not None:
            raise error
        return saved

    async def _list_events(self, run_id):
        if await self._get(run_id) is None:
            return []
        async with self.connection.execute(
            "SELECT * FROM events WHERE run_id=? ORDER BY event_seq", (run_id,)
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(row, data=json.loads(row["data"])) for row in rows]

    # 按递增序号读取运行事件；after_seq 是已收到的最后序号，limit 是本次最多返回条数。
    async def list_events(self, run_id: str, *, after_seq=0, limit=None):
        async with self._lock:
            if await self._get(run_id) is None:
                return []
            async with self.connection.execute(
                "SELECT * FROM events WHERE run_id=? AND event_seq>? ORDER BY event_seq LIMIT ?",
                (run_id, after_seq, -1 if limit is None else limit),
            ) as cursor:
                return [dict(row, data=json.loads(row["data"])) for row in await cursor.fetchall()]

    async def thread_runs(self, thread_id):
        async with self._lock:
            async with self.connection.execute(
                "SELECT r.run_id FROM runs r JOIN threads t ON t.thread_id=r.thread_id WHERE r.thread_id=? AND t.owner_id=? ORDER BY r.created_at,r.run_id",
                (thread_id, self.owner_id),
            ) as cursor:
                return [row["run_id"] for row in await cursor.fetchall()]

    # 返回运行记录及其事件、子任务和结果；运行不存在时返回 None。
    async def history(self, run_id: str):
        async with self._lock:
            record = await self._get(run_id)
            return (
                {
                    "run": record,
                    "events": await self._list_events(run_id),
                    "subtasks": await self._list_subtasks(run_id),
                    "results": await self._historical_results(run_id),
                }
                if record
                else None
            )

    async def list_active(self):
        async with self._lock:
            async with self.connection.execute(
                "SELECT r.* FROM runs r JOIN threads t ON t.thread_id=r.thread_id WHERE t.owner_id=? AND r.status IN ('queued','running')",
                (self.owner_id,),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    # 同一会话只允许一轮处于排队或运行中；冲突时返回已有运行 ID，供前端定位。
    async def create(self, thread_id: str, question: str, *, run_id: str | None = None, event=None) -> dict:
        run_id = run_id or str(uuid4())
        validate_identifier(run_id)
        validate_identifier(thread_id)
        workspace = f"session_{thread_id}/run_{run_id}"
        record = dict(
            run_id=run_id,
            thread_id=thread_id,
            question=question,
            status="queued",
            answer=None,
            error=None,
            created_at=_now(),
            ended_at=None,
        )
        async with self._lock:
            try:
                if not await self._owns_thread(thread_id):
                    raise ValueError("Owned thread required")
                await self.connection.execute(
                    "INSERT INTO runs (run_id,thread_id,question,status,created_at,workspace) VALUES (?,?,?,'queued',?,?)",
                    (run_id, thread_id, question, record["created_at"], workspace),
                )
                if event is not None:
                    record["saved_event"] = await self._append_event(event)
                await self.connection.commit()
            except aiosqlite.IntegrityError:
                await self.connection.rollback()
                async with self.connection.execute(
                    "SELECT run_id FROM runs WHERE thread_id=? AND status IN ('queued','running')", (thread_id,)
                ) as cursor:
                    existing = await cursor.fetchone()
                if existing:
                    raise RunConflict(existing["run_id"]) from None
                raise
            except BaseException:
                await self.connection.rollback()
                raise
            return record

    async def _get(self, run_id):
        async with self.connection.execute(
            "SELECT r.* FROM runs r JOIN threads t ON t.thread_id=r.thread_id WHERE r.run_id=? AND t.owner_id=?",
            (run_id, self.owner_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        record = dict(row)
        record["completion"] = None
        record["terminal_event_seq"] = 0
        if record["status"] in TERMINAL:
            async with self.connection.execute(
                "SELECT data,event_seq FROM events WHERE run_id=? AND call_id=? AND event IN "
                "('task_result','error','run_cancelled','run_timed_out','run_interrupted') ORDER BY event_seq DESC LIMIT 1",
                (run_id, run_id),
            ) as cursor:
                event = await cursor.fetchone()
            if event is not None:
                record["completion"] = json.loads(event["data"]).get("completion")
                record["terminal_event_seq"] = event["event_seq"]
        # Read the saved public projection, never live mutable context or raw work/evidence files.
        # Once terminal, a late progress event cannot replace the winning terminal summary.
        cutoff = record["terminal_event_seq"] if record["status"] in TERMINAL else 9223372036854775807
        async with self.connection.execute(
            "SELECT data,event_seq FROM events WHERE run_id=? AND event_seq<=? "
            "AND json_type(data,'$.required_work')='array' ORDER BY event_seq DESC LIMIT 1",
            (run_id, cutoff),
        ) as cursor:
            work = await cursor.fetchone()
        record["required_work"] = json.loads(work["data"])["required_work"] if work is not None else None
        record["required_work_seq"] = work["event_seq"] if work is not None else 0
        return record

    async def get(self, run_id: str) -> dict | None:
        async with self._lock:
            return await self._get(run_id)

    async def start(self, run_id: str, *, event=None):
        async with self._lock:
            try:
                if await self._get(run_id) is None:
                    return None if event is not None else False
                cursor = await self.connection.execute(
                    "UPDATE runs SET status='running' WHERE run_id=? AND status='queued'", (run_id,)
                )
                changed = cursor.rowcount == 1
                await cursor.close()
                saved = await self._append_event(event) if changed and event is not None else None
                await self.connection.commit()
                return saved if event is not None else changed
            except BaseException:
                await self.connection.rollback()
                raise

    # 只允许活动状态首次转为终态，后续成功、取消或迟到回调不能重写已保存的结果。
    async def finish(self, run_id: str, status: str, *, answer=None, error=None, event=None, coverage="unknown"):
        if status not in TERMINAL:
            raise ValueError(f"Not a terminal status: {status}")
        if status == "completed" and not isinstance(answer, str):
            raise ValueError("A completed run requires an answer")
        async with self._lock:
            try:
                if await self._get(run_id) is None:
                    return None if event is not None else False
                cursor = await self.connection.execute(
                    """UPDATE runs SET status=?,answer=?,error=?,ended_at=?,coverage=?
                       WHERE run_id=? AND status IN ('queued','running')""",
                    (status, answer, error, _now(), coverage, run_id),
                )
                changed = cursor.rowcount == 1
                await cursor.close()
                if changed:
                    await self.connection.execute(
                        """UPDATE subtasks SET status=?,result=NULL,error=?,ended_at=?
                           WHERE run_id=? AND status IN ('queued','running')""",
                        (
                            "cancelled" if status == "cancelled" else "interrupted",
                            error or "Parent run ended",
                            _now(),
                            run_id,
                        ),
                    )
                saved = await self._append_event(event) if changed and event is not None else None
                await self.connection.commit()
                return saved if event is not None else changed
            except BaseException:
                await self.connection.rollback()
                raise

    async def interrupt_active(self, reason: str):
        """Settle active runs and children without replacing prior terminal output."""
        for record in await self.list_active():
            await self.finish(record["run_id"], "interrupted", error=reason)

    async def close(self):
        async with self._lock:
            await self.connection.close()

    async def _owns_thread(self, thread_id):
        async with self.connection.execute(
            "SELECT 1 FROM threads WHERE thread_id=? AND owner_id=?", (thread_id, self.owner_id)
        ) as cursor:
            return await cursor.fetchone() is not None

    async def owns_thread(self, thread_id):
        async with self._lock:
            return await self._owns_thread(thread_id)

    async def create_thread(self, thread_id=None):
        # Thread identities are assigned by the server.
        thread_id = validate_identifier(thread_id or str(uuid4()))
        async with self._lock:
            try:
                await self.connection.execute(
                    "INSERT OR IGNORE INTO threads VALUES(?,?,?)", (thread_id, self.owner_id, _now())
                )
                if not await self._owns_thread(thread_id):
                    raise ValueError("Thread belongs to another owner")
                await self.connection.commit()
            except BaseException:
                await self.connection.rollback()
                raise
        return thread_id
