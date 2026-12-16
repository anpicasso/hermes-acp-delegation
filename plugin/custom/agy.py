"""Antigravity ACP extensions."""

import asyncio
import re

import acp

from .base import Adapter


class Antigravity(Adapter):
    def __init__(self):
        self.extra = None

    @classmethod
    def detect(cls, hello, command):
        info = hello.agent_info
        if not info or info.name != "Antigravity ACP Server":
            return None
        adapter = cls()
        if re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}", info.version) and tuple(
            map(int, info.version.split("."))
        ) >= (1, 5, 0):
            adapter.fallback_steer = adapter.concurrent_prompt
        return adapter

    @property
    def accepting(self):
        return self.extra is None

    async def concurrent_prompt(self, session, target, message):
        # ponytail: one correction per prompt. The reply can outlive the original request.
        async def send_if_active():
            if target.done() or not session.steering or not session.sid:
                return None
            return await session.conn.prompt(session_id=session.sid, prompt=[acp.text_block(message)])

        extra = self.extra = asyncio.create_task(send_if_active())
        await asyncio.sleep(0)  # Check the turn before acknowledging submission.
        if extra.done() and extra.result() is None:
            return {"status": "not_injected", "error": "Antigravity turn ended before submission."}
        return {"status": "submitted", "note": "Submitted to Antigravity; injection is not confirmed."}

    async def finish(self, session, result):
        if self.extra is not None:
            second = await session.request(self.extra)
            if (
                second is not None
                and result.stop_reason == "end_turn"
                and (second.usage or second.stop_reason != "end_turn")
            ):
                return second
        return result

    async def cleanup(self):
        if self.extra is not None:
            self.extra.cancel()
            await asyncio.gather(self.extra, return_exceptions=True)
            self.extra = None