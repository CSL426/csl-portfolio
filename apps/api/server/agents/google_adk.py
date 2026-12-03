"""Google ADK-backed agent.

Wraps a `google.adk.agents.LlmAgent` so it speaks our `BaseAgent` interface.
One `LlmAgent` + `InMemoryRunner` instance is shared across users; each
`(source, user_id)` gets its own ADK session, so LINE and web stay separate.

Like the Claude agent, idle sessions expire after `adk_session_ttl_seconds`,
at most `adk_max_sessions` are kept, and a conversation longer than
`adk_max_turns` starts over. Turns for one session run one at a time, and a
turn that fails is rolled back so a retry does not send the question twice.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from server.agents.base import AgentContext, AgentReply, BaseAgent
from server.core.config import get_settings
from server.core.logging import get_logger

if TYPE_CHECKING:
    from google.adk.agents import LlmAgent
    from google.adk.runners import InMemoryRunner
    from google.adk.sessions import Session

logger = get_logger(__name__)

_ids = itertools.count(1)


@dataclass
class _Session:
    user_id: str
    last_used: float
    # A fresh ADK id per conversation: a turn still running after a reset or a
    # restart writes to the old id, never into the conversation that replaced it.
    adk_id: str
    turns: int = 0
    created: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _adk_id(session_id: str) -> str:
    return f"{session_id}#{next(_ids)}"


class GoogleADKAgent(BaseAgent):
    name = "gemini"

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.settings = get_settings()
        self._clock = clock
        self._llm: LlmAgent | None = None
        self._runner: InMemoryRunner | None = None
        self._sessions: OrderedDict[str, _Session] = OrderedDict()

    def _ensure_runner(self) -> bool:
        """Lazily build the LlmAgent + Runner. Returns False if not configured."""

        if self._runner is not None:
            return True
        if not self.settings.adk_configured:
            return False

        # ADK reads GOOGLE_API_KEY from env at LlmAgent construction time.
        if self.settings.google_api_key:
            os.environ.setdefault("GOOGLE_API_KEY", self.settings.google_api_key)

        from google.adk.agents import LlmAgent
        from google.adk.runners import InMemoryRunner

        self._llm = LlmAgent(
            model=self.settings.adk_model,
            name="spark_agent",
            instruction=self.settings.adk_instruction,
        )
        self._runner = InMemoryRunner(agent=self._llm, app_name=self.settings.adk_app_name)
        return True

    def _session(self, session_id: str) -> tuple[_Session, list[_Session]]:
        """Return the visitor's session and the idle ones evicted to make room."""

        now = self._clock()
        session = self._sessions.get(session_id)
        if session is None:
            session = _Session(user_id=session_id, last_used=now, adk_id=_adk_id(session_id))
            self._sessions[session_id] = session
        session.last_used = now
        self._sessions.move_to_end(session_id)

        evicted: list[_Session] = []
        # Oldest first, so the loop can stop at the first session worth keeping.
        for sid, candidate in list(self._sessions.items()):
            expired = now - candidate.last_used > self.settings.adk_session_ttl_seconds
            over_capacity = len(self._sessions) > self.settings.adk_max_sessions
            if not expired and not over_capacity:
                break
            if not candidate.lock.locked():
                evicted.append(self._sessions.pop(sid))
        return session, evicted

    async def _delete(self, session: _Session) -> None:
        assert self._runner is not None
        service = self._runner.session_service
        app_name = self.settings.adk_app_name
        await service.delete_session(
            app_name=app_name, user_id=session.user_id, session_id=session.adk_id
        )
        # InMemorySessionService keeps an empty dict per user after the last
        # session goes, which on a public endpoint would grow without bound.
        users = getattr(service, "sessions", {}).get(app_name, {})
        if not users.get(session.user_id, True):
            del users[session.user_id]

    async def _restore(self, session: _Session, snapshot: Session) -> None:
        """Put the stored conversation back to how it was before a failed turn."""

        assert self._runner is not None
        service = self._runner.session_service
        await self._delete(session)
        restored = await service.create_session(
            app_name=self.settings.adk_app_name,
            user_id=session.user_id,
            session_id=session.adk_id,
        )
        for event in snapshot.events:
            await service.append_event(restored, event)

    async def reset(self, source: str, user_id: str) -> None:
        session = self._sessions.pop(f"{source}:{user_id}", None)
        if session is None or self._runner is None:
            return
        await self._delete(session)

    async def _run(self, session_id: str, session: _Session, message: str) -> str:
        assert self._runner is not None
        from google.genai import types as gtypes

        service = self._runner.session_service
        app_name = self.settings.adk_app_name
        if session.turns >= self.settings.adk_max_turns:
            # Start over rather than trimming earlier turns.
            await self._delete(session)
            session.adk_id, session.turns, session.created = _adk_id(session_id), 0, False
        if not session.created:
            await service.create_session(
                app_name=app_name, user_id=session.user_id, session_id=session.adk_id
            )
            session.created = True
        snapshot = await service.get_session(
            app_name=app_name, user_id=session.user_id, session_id=session.adk_id
        )

        content = gtypes.Content(role="user", parts=[gtypes.Part(text=message)])
        final_parts: list[str] = []
        try:
            async for event in self._runner.run_async(
                user_id=session.user_id,
                session_id=session.adk_id,
                new_message=content,
            ):
                # Prefer final-response events; fall back to any text content.
                is_final = getattr(event, "is_final_response", None)
                take = is_final() if callable(is_final) else True
                if not take:
                    continue
                event_content = getattr(event, "content", None)
                if not event_content or not getattr(event_content, "parts", None):
                    continue
                for part in event_content.parts:
                    text = getattr(part, "text", None)
                    if text:
                        final_parts.append(text)
        except Exception:
            # ADK stores the question before calling the model, so without this a
            # retry after a 429 sends it twice. Skip it once the visitor cleared
            # the chat, or the deleted conversation would come back.
            if snapshot is not None and self._sessions.get(session_id) is session:
                try:
                    await self._restore(session, snapshot)
                except Exception:
                    logger.exception("adk_restore_failed", session_id=session_id)
            raise
        session.turns += 1
        return "".join(final_parts).strip()

    async def handle(self, ctx: AgentContext) -> AgentReply:
        session_id = f"{ctx.source}:{ctx.user_id}"
        try:
            if not self._ensure_runner():
                # Visitors see the reply, so keep setup details in the log.
                logger.warning("adk_not_configured", hint="set GOOGLE_API_KEY")
                return AgentReply(text="（Gemini 目前未開放，請改用 /claude）")

            session, evicted = self._session(session_id)
            for old in evicted:
                await self._delete(old)
            async with session.lock:
                text = await self._run(session_id, session, ctx.message)
        except Exception as exc:
            logger.exception("adk_run_failed", session_id=session_id)
            # The key sits on a free-tier project, so quota runs out long before
            # anything else breaks; tell visitors to wait rather than hint at logs.
            if getattr(exc, "code", None) == 429:
                return AgentReply(text="（Gemini 免費額度暫時用完，請稍後再試，或換成 Claude）")
            return AgentReply(text="（Gemini 暫時無法回覆，請稍後再試，或換成 Claude）")

        return AgentReply(text=text or "（模型沒有回覆內容）")
