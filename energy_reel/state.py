"""Persistent run state: which stories were already handled, what was published.

Stored as one small JSON file so it can live in the repo (GitHub Actions) or on a VPS disk.
Writes are atomic (temp file + rename) so a crash never corrupts it.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, List

from .models import Article
from .textutil import sha


def url_key(url: str) -> str:
    u = re.sub(r"[?#].*$", "", url.strip().lower()).rstrip("/")
    return "url:" + sha(u)


def title_key(title: str) -> str:
    t = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    return "title:" + sha(t)


def keys_for(a: Article) -> List[str]:
    return [url_key(a.url), title_key(a.title)]


class State:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.data = {"seen": {}, "published": []}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                # A corrupt state file must not stop the daily run; keep a backup and start fresh.
                self.path.rename(self.path.with_suffix(".corrupt.json"))
        self.data.setdefault("seen", {})
        self.data.setdefault("published", [])

    def is_seen(self, a: Article, rejected_ttl_hours: float = 20) -> bool:
        """Published/handled stories stay seen. *Rejected* ones expire after a day so a story that lacked
        corroboration this morning can be re-checked tomorrow once other outlets have covered it."""
        now = datetime.now(timezone.utc)
        for k in keys_for(a):
            v = self.data["seen"].get(k)
            if not v:
                continue
            if v.get("status") == "rejected":
                try:
                    if (now - datetime.fromisoformat(v["at"])).total_seconds() / 3600 >= rejected_ttl_hours:
                        continue
                except (KeyError, ValueError):
                    continue
            return True
        return False

    def mark(self, articles: Iterable[Article], status: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        for a in articles:
            for k in keys_for(a):
                self.data["seen"][k] = {"at": now, "status": status, "title": a.title[:120]}

    def record_published(self, entry: dict) -> None:
        self.data["published"].append(entry)
        self.data["published"] = self.data["published"][-200:]

    def already_published_today(self, date: str, lang: str) -> bool:
        return any(p.get("date") == date and p.get("lang") == lang for p in self.data["published"])

    def prune(self, days: int = 45) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        keep = {}
        for k, v in self.data["seen"].items():
            try:
                if datetime.fromisoformat(v["at"]) >= cutoff:
                    keep[k] = v
            except (KeyError, ValueError):
                continue
        self.data["seen"] = keep

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)
