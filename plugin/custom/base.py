"""Common ACP behavior. Override only the parts a client handles differently."""

import asyncio
import json
import math
import re


def quota_summary(pools):
    """Keep counters, not account details, labels, links or arbitrary agent output."""
    def fields(record, *names):
        return {
            k: v for k in names
            if isinstance(v := record.get(k), str) and re.fullmatch(r"[a-zA-Z0-9._:+-]{1,80}", v)
        }

    counters = {"used", "remaining", "usedPercent", "remainingPercent", "status"}
    result = []
    for pool in pools[:32]:
        entry = fields(pool, "poolId", "state")
        if "poolId" not in entry:
            continue
        meters = []
        for meter in pool.get("meters", [])[:32]:
            item = fields(meter, "meterId", "unit", "window", "resetsAt", "status")
            for key in ("used", "limit", "remaining", "usedPercent", "remainingPercent"):
                value = meter.get(key)
                if type(value) in (int, float) and value >= 0 and math.isfinite(value):
                    item[key] = value
            if "meterId" in item and counters.intersection(item):
                meters.append(item)
        if meters or "state" in entry:
            result.append({**entry, "meters": meters})
    return {"pools": result} if result else None


class Adapter:
    fallback_steer = None
    accepting = True

    def command(self, args):
        return args.get("command") or args.get("cmd") or args.get("CommandLine")

    def path(self, args):
        return args.get("path") or args.get("file_path") or args.get("filePath") or args.get("Path")

    async def quota(self, session, advertised):
        try:
            async with asyncio.timeout(5):
                if advertised:
                    # SDK 0.9 has no quota method and ext_method prepends an underscore.
                    snapshot = await session.request(session.conn._conn.send_request("quota/status", {}))
                    pools = snapshot["pools"]
                elif await session.has_usage_command():
                    text, _ = await session.prompt("/usage", yolo=False)
                    pools = self.parse_usage(text)
                else:
                    pools = await self.fallback_quota(session)
                return quota_summary(pools)
        except Exception:  # noqa: BLE001 - optional data must not break discovery or leak replies
            return None

    def parse_usage(self, text):
        # /usage has no standard response. Never infer account quota from context or token counts.
        if text.startswith("{"):
            return json.loads(text)["pools"]
        windows = {"daily": "P1D", "weekly": "P7D", "monthly": "P1M"}
        meters = {}
        for match in re.finditer(
            r"^[ \t]*(?:- )?(daily|weekly|monthly) limit (remaining|used): ([0-9]{1,3})%"
            r"(?: \(resets (\d{4}-\d\d-\d\d) (\d\d:\d\d) UTC\))?[ \t]*\r?$", text, re.IGNORECASE | re.MULTILINE | re.ASCII
        ):
            period, counter = match[1].lower(), match[2].lower()
            if int(match[3]) > 100:
                continue
            meter = meters.setdefault(period, {"meterId": period, "window": windows[period]})
            meter[counter + "Percent"] = int(match[3])
            if match[4]:
                meter["resetsAt"] = f"{match[4]}T{match[5]}:00Z"
        return [{"poolId": "usage", "meters": list(meters.values())}]

    async def fallback_quota(self, session):
        return []

    def steering_for(self, hello):
        # Prefer the shared extension without losing the agent's other customizations.
        steering = (hello.field_meta or {}).get("steering")
        if isinstance(steering, dict) and steering.get("supported") is True:
            return self.shared_steer
        return self.fallback_steer

    async def shared_steer(self, session, target, message):
        # The SDK adds the leading underscore to extension method names.
        reply = await session.conn.ext_method(
            "session/steering",
            {
                "sessionId": session.sid,
                "prompt": [{"type": "text", "text": message}],
                "_meta": {"steering": {"idleBehavior": "promptRequired"}},
            },
        )
        outcome = reply.get("outcome")
        if outcome == "injected":
            return {"status": "injected", "note": "The agent accepted the correction into the running turn."}
        if outcome == "promptRequired":
            return {
                "status": "not_injected",
                "error": "Agent has no accepting turn. Use continue after completion.",
            }
        if outcome == "failed":
            return {"status": "failed", "error": "Agent rejected the correction."}
        if outcome == "startedNewTurn":
            session.auto_approve = False
            session.steering = None
            return {
                "status": "started_new_turn",
                "error": "Agent started another turn despite the idle guard. Do not resend.",
            }

    async def finish(self, session, result):
        return result

    async def cleanup(self):
        pass