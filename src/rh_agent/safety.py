"""Kill switch and alerts."""

from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path


class KillSwitch:
    """Trading halts while data/KILL exists or RH_AGENT_KILL=1. Exits are halted too:
    a kill means 'stop touching the account', and you take over by hand."""

    def __init__(self, data_dir: Path):
        self.path = data_dir / "KILL"

    def active(self) -> bool:
        return self.path.exists() or os.environ.get("RH_AGENT_KILL") == "1"

    def reason(self) -> str:
        return self.path.read_text().strip() if self.path.exists() else "RH_AGENT_KILL=1"

    def trip(self, reason: str) -> None:
        self.path.write_text(reason + "\n")

    def reset(self) -> None:
        self.path.unlink(missing_ok=True)


class Alerts:
    """POSTs to ALERT_WEBHOOK_URL (Slack and Discord incoming webhooks both work). Prints otherwise."""

    def __init__(self) -> None:
        self.url = os.environ.get("ALERT_WEBHOOK_URL", "")
        self.sent: list[str] = []

    def send(self, text: str) -> None:
        self.sent.append(text)
        print(f"ALERT: {text}")
        if not self.url:
            return
        body = json.dumps({"text": text, "content": text}).encode()
        req = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            print(f"alert webhook failed: {e}")
