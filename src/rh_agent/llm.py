"""The LLM reviewer. It sees code-generated candidates plus context (earnings dates, recent
SEC filings, current positions) and returns approve/reject + an optional size reduction.

It cannot add symbols, raise size, move stops, or place orders. Any failure rejects
everything (fail closed).
"""

from __future__ import annotations

import json
import os
from typing import Protocol

from pydantic import ValidationError

from .config import LLMCfg
from .models import Candidate, Decision

# Prefix for rejections caused by errors rather than judgment. These aren't cached for the day.
FAIL_CLOSED = "[fail-closed]"

SYSTEM_PROMPT = """You are the risk-aware reviewer for a small, rules-based equity strategy.
Code has already found candidates that match a technical setup. Your job is to catch the
cases where the setup is likely a trap: the dip is explained by bad news, a material filing,
an imminent event, or anything that makes a quick mean-reversion bounce unlikely.

Rules:
- Review every candidate you are given and only those candidates.
- Reject when in doubt. A missed trade costs nothing; a bad one costs money.
- size_factor is between 0 and 1. Use < 1 to shrink a trade you approve with reservations.
- You cannot change stops, targets, symbols or increase size.
- Keep each rationale to one or two sentences citing the specific context you used.
- Call the submit_decisions tool exactly once."""

DECISION_TOOL = {
    "name": "submit_decisions",
    "description": "Submit one decision per candidate.",
    "input_schema": {
        "type": "object",
        "properties": {
            "decisions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "symbol": {"type": "string"},
                        "action": {"type": "string", "enum": ["approve", "reject"]},
                        "size_factor": {"type": "number", "minimum": 0, "maximum": 1},
                        "rationale": {"type": "string"},
                    },
                    "required": ["symbol", "action", "size_factor", "rationale"],
                },
            }
        },
        "required": ["decisions"],
    },
}


class Reviewer(Protocol):
    async def review(self, candidates: list[Candidate], context: dict) -> list[Decision]: ...


class ApproveAllReviewer:
    """Pure-code baseline (llm.enabled: false). Useful for measuring whether the LLM adds value."""

    async def review(self, candidates: list[Candidate], context: dict) -> list[Decision]:
        return [Decision(symbol=c.symbol, action="approve", rationale="LLM disabled") for c in candidates]


def parse_decisions(raw: object, candidates: list[Candidate]) -> list[Decision]:
    """Validate the model output. Unknown symbols are dropped; missing ones are rejected."""
    wanted = {c.symbol.upper() for c in candidates}
    got: dict[str, Decision] = {}
    items = raw.get("decisions", []) if isinstance(raw, dict) else []
    for item in items if isinstance(items, list) else []:
        try:
            if isinstance(item, dict) and "size_factor" in item:
                item = {**item, "size_factor": min(max(float(item["size_factor"]), 0.0), 1.0)}
            d = Decision(**item)
        except (ValidationError, TypeError, ValueError):
            continue
        sym = d.symbol.upper()
        if sym in wanted and sym not in got:
            got[sym] = d.model_copy(update={"symbol": sym})
    return [
        got.get(sym, Decision(symbol=sym, action="reject", size_factor=0.0, rationale=f"{FAIL_CLOSED} no valid decision returned"))
        for sym in (c.symbol.upper() for c in candidates)
    ]


class ClaudeReviewer:
    def __init__(self, cfg: LLMCfg):
        import anthropic

        self.cfg = cfg
        self.client = anthropic.AsyncAnthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))

    async def review(self, candidates: list[Candidate], context: dict) -> list[Decision]:
        if not candidates:
            return []
        payload = {
            "candidates": [c.model_dump() for c in candidates],
            "context": context,
        }
        try:
            msg = await self.client.messages.create(
                model=self.cfg.model,
                max_tokens=self.cfg.max_tokens,
                system=SYSTEM_PROMPT,
                tools=[DECISION_TOOL],
                tool_choice={"type": "tool", "name": "submit_decisions"},
                messages=[{"role": "user", "content": json.dumps(payload, default=str, indent=1)}],
            )
            raw = next((b.input for b in msg.content if getattr(b, "type", "") == "tool_use"), None)
        except Exception as e:  # network, auth, rate limit, anything
            return [Decision(symbol=c.symbol, action="reject", size_factor=0.0, rationale=f"{FAIL_CLOSED} LLM error: {e}")
                    for c in candidates]
        return parse_decisions(raw, candidates)
