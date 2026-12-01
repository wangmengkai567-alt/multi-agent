"""Gate a simulated graph while exercising real HTTP run scheduling."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

from langchain_core.messages import AIMessage
from runtime_fixtures import OfflineEnvironment

from agent import main_agent as runtime
from agent.runtime.context import get_run_context
from api import server


class GatedAgent:
    def __init__(self):
        self.started = asyncio.Queue()
        self.gates = {}
        self.contexts = {}
        self.answers = {}

    async def astream(self, inputs, config, stream_mode):
        context = get_run_context()
        self.contexts[context.run_id] = context
        gate = self.gates[context.run_id] = asyncio.Event()
        await self.started.put(context.run_id)
        await gate.wait()
        answer = f"answer:{context.thread_id}:{context.run_id}"
        assert get_run_context() is context
        self.answers[context.run_id] = answer
        yield {"any_node": {"messages": [AIMessage(content=answer)]}}

    async def aget_state(self, config):
        return SimpleNamespace(
            values={"messages": [AIMessage(content=self.answers[config["configurable"]["thread_id"]])]}, next=()
        )


@asynccontextmanager
async def service_runtime(sandbox_dir, monkeypatch):
    agent = GatedAgent()
    environment = OfflineEnvironment(sandbox_dir)
    environment.configure(monkeypatch)
    await environment.migrate()
    monkeypatch.setattr(runtime, "_build_agent", lambda saver: agent)
    async with environment.client() as client:
        yield client, agent


async def wait_started(agent):
    return await asyncio.wait_for(agent.started.get(), timeout=3)


async def complete(agent, run_id):
    task = server.app.state.run_tasks[run_id]
    agent.gates[run_id].set()
    await asyncio.gather(task, return_exceptions=True)
