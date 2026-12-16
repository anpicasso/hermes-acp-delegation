"""Kiro ACP extensions."""

from .base import Adapter


class Kiro(Adapter):
    @classmethod
    def detect(cls, hello, command):
        meta = getattr(hello.agent_capabilities, "field_meta", None) or {}
        kiro = meta.get("kiro")
        if not isinstance(kiro, dict):
            return None
        adapter = cls()
        methods = kiro.get("extensionMethods")
        if (isinstance(methods, list) and "_session/steer" in methods) or "--agent-engine=v3" in command:
            adapter.fallback_steer = adapter.queue
        return adapter

    async def fallback_quota(self, session):
        reply = await session.request(session.conn.ext_method("kiro/account/getUsage", {}))
        if reply.get("success") is not True:
            return []
        data = reply["data"]
        meters = []
        for row in data["usageBreakdowns"]:
            if row.get("resourceType") == "CREDIT":
                meter = {
                    "meterId": "credits", "unit": "credits", "used": row.get("used"),
                    "resetsAt": data.get("billingCycleReset"),
                }
                if row.get("hasLimit") is not False:
                    meter["limit"] = row.get("limit")
                meters.append(meter)
        return [{"poolId": "kiro", "meters": meters}]

    async def queue(self, session, target, message):
        reply = await session.conn.ext_method("session/steer", {"sessionId": session.sid, "message": message})
        mid = reply.get("messageId")
        if reply.get("queued") is True and isinstance(mid, str) and mid.strip():
            return {"status": "queued", "note": "Queued by Kiro, not confirmed as injected."}