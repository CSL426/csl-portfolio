"""GoogleADKAgent against a real InMemoryRunner with a scripted model."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import InMemoryRunner
from google.genai import types
from pydantic import Field
from server.agents import AgentContext
from server.agents.google_adk import GoogleADKAgent


class _QuotaError(Exception):
    code = 429


class _ScriptedLlm(BaseLlm):
    """Echoes the last question; records what the model was sent each call."""

    model: str = "scripted"
    seen: list[list[tuple[str, str]]] = Field(default_factory=list)
    fail_with: list[Exception] = Field(default_factory=list)
    delay: float = 0.0

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        turns = [
            (c.role or "", (c.parts or [types.Part()])[0].text or "") for c in llm_request.contents
        ]
        self.seen.append(turns)
        await asyncio.sleep(self.delay)
        if self.fail_with:
            raise self.fail_with.pop(0)
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text=f"re:{turns[-1][1]}")])
        )


def _agent(clock: Any = None) -> tuple[GoogleADKAgent, _ScriptedLlm]:
    agent = GoogleADKAgent(clock=clock) if clock else GoogleADKAgent()
    llm = _ScriptedLlm()
    agent._llm = LlmAgent(model=llm, name="t", instruction="x")
    agent._runner = InMemoryRunner(agent=agent._llm, app_name=agent.settings.adk_app_name)
    return agent, llm


def _ctx(message: str, user_id: str = "u") -> AgentContext:
    return AgentContext(user_id=user_id, source="test", message=message)


def _stored(agent: GoogleADKAgent) -> int:
    assert agent._runner is not None
    users = agent._runner.session_service.sessions.get(agent.settings.adk_app_name, {})  # type: ignore[attr-defined]
    return sum(len(sessions) for sessions in users.values())


@pytest.mark.asyncio
async def test_gemini_remembers_the_previous_turn() -> None:
    agent, llm = _agent()
    await agent.handle(_ctx("one"))
    reply = await agent.handle(_ctx("two"))
    assert reply.text == "re:two"
    assert llm.seen[-1] == [("user", "one"), ("model", "re:one"), ("user", "two")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "expected"),
    [(_QuotaError(), "額度"), (RuntimeError("boom"), "暫時無法回覆")],
)
async def test_gemini_failure_reply_hides_internals(exc: Exception, expected: str) -> None:
    agent, llm = _agent()
    llm.fail_with.append(exc)
    reply = await agent.handle(_ctx("hi"))
    assert expected in reply.text
    assert "log" not in reply.text
    assert "Claude" in reply.text


@pytest.mark.asyncio
async def test_gemini_retry_after_quota_error_sends_the_question_once() -> None:
    agent, llm = _agent()
    await agent.handle(_ctx("one"))
    llm.fail_with.append(_QuotaError())
    await agent.handle(_ctx("two"))
    await agent.handle(_ctx("two"))
    assert llm.seen[-1] == [("user", "one"), ("model", "re:one"), ("user", "two")]


@pytest.mark.asyncio
async def test_gemini_session_setup_failure_returns_friendly_reply() -> None:
    agent, _ = _agent()

    async def _down(**_: Any) -> None:
        raise RuntimeError("session store down")

    agent._runner.session_service.create_session = _down  # type: ignore[union-attr, method-assign]
    reply = await agent.handle(_ctx("hi"))
    assert "暫時無法回覆" in reply.text


@pytest.mark.asyncio
async def test_gemini_concurrent_turns_run_one_at_a_time() -> None:
    agent, llm = _agent()
    llm.delay = 0.02
    await asyncio.gather(*(agent.handle(_ctx(f"c{i}")) for i in range(3)))
    # Every call after the first sees the previous question answered.
    for turns in llm.seen:
        roles = [role for role, _ in turns]
        assert roles == ["user", "model"] * (len(roles) // 2) + ["user"]


@pytest.mark.asyncio
async def test_gemini_idle_sessions_expire(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    agent, _ = _agent(clock=lambda: now[0])
    monkeypatch.setattr(agent.settings, "adk_session_ttl_seconds", 60)
    await agent.handle(_ctx("one", user_id="alice"))
    now[0] = 61.0
    await agent.handle(_ctx("two", user_id="bob"))
    assert list(agent._sessions) == ["test:bob"]
    assert _stored(agent) == 1


@pytest.mark.asyncio
async def test_gemini_session_count_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    agent, _ = _agent()
    monkeypatch.setattr(agent.settings, "adk_max_sessions", 2)
    for name in ("a", "b", "c", "d"):
        await agent.handle(_ctx("hi", user_id=name))
    assert list(agent._sessions) == ["test:c", "test:d"]
    assert _stored(agent) == 2
    assert agent._runner is not None
    users = agent._runner.session_service.sessions[agent.settings.adk_app_name]  # type: ignore[attr-defined]
    assert set(users) == {"test:c", "test:d"}


@pytest.mark.asyncio
async def test_gemini_long_conversation_starts_over(monkeypatch: pytest.MonkeyPatch) -> None:
    agent, llm = _agent()
    monkeypatch.setattr(agent.settings, "adk_max_turns", 2)
    for message in ("one", "two", "three"):
        await agent.handle(_ctx(message))
    assert llm.seen[-1] == [("user", "three")]
    assert _stored(agent) == 1


@pytest.mark.asyncio
async def test_gemini_reset_during_a_turn_keeps_the_new_conversation_clean() -> None:
    agent, llm = _agent()
    await agent.handle(_ctx("old"))
    llm.delay = 0.05
    in_flight = asyncio.create_task(agent.handle(_ctx("still running")))
    await asyncio.sleep(0.01)
    await agent.reset("test", "u")
    await in_flight
    llm.delay = 0.0
    await agent.handle(_ctx("new"))
    assert llm.seen[-1] == [("user", "new")]
    assert _stored(agent) == 1


@pytest.mark.asyncio
async def test_gemini_reset_during_a_failing_turn_does_not_restore_it() -> None:
    agent, llm = _agent()
    llm.delay = 0.05
    llm.fail_with.append(_QuotaError())
    in_flight = asyncio.create_task(agent.handle(_ctx("hi")))
    await asyncio.sleep(0.01)
    await agent.reset("test", "u")
    await in_flight
    assert _stored(agent) == 0
