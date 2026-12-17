"""Failure/summary notifications and a dead-man's-switch heartbeat. Never raises."""
from __future__ import annotations

import logging
from typing import Optional

from .config import Config
from .http import Http

log = logging.getLogger("energy_reel")

_ICON = {"info": "ℹ️", "warn": "⚠️", "error": "🚨"}


class Alerts:
    def __init__(self, cfg: Config, http: Optional[Http] = None):
        self.cfg = cfg
        self.http = http or Http(timeout=10)
        self.webhook = None if cfg.dry_run else cfg.secret(cfg.alerts.webhook_env, required=False)
        self.heartbeat_url = None if cfg.dry_run else cfg.secret(cfg.alerts.healthcheck_env, required=False)
        self.sent: list = []  # kept for tests / run summary

    def send(self, level: str, title: str, body: str = "") -> None:
        text = f"{_ICON.get(level, '')} [{self.cfg.persona.name} bot] {title}"
        if body:
            text += f"\n{body}"
        self.sent.append((level, title, body))
        getattr(log, {"info": "info", "warn": "warning", "error": "error"}.get(level, "info"))(
            "ALERT %s: %s %s", level, title, body[:500]
        )
        if not self.webhook:
            return
        try:
            # Slack reads "text"; Discord reads "content". Each ignores the other key.
            self.http.request("POST", self.webhook, json={"text": text, "content": text[:1900]}, attempts=2)
        except Exception as e:  # alerting must never break the pipeline
            log.error("Alert webhook failed: %s", e)

    def heartbeat(self, ok: bool) -> None:
        if not self.heartbeat_url:
            return
        url = self.heartbeat_url.rstrip("/") + ("" if ok else "/fail")
        try:
            self.http.request("GET", url, attempts=2)
        except Exception as e:
            log.error("Heartbeat failed: %s", e)
