"""Thin requests wrapper: timeouts, retries, error classification, token-safe logging."""
from __future__ import annotations

from typing import Optional
from urllib.parse import urlparse

import requests

from .errors import AuthError, PermanentError, TransientError, with_retry

UA = "EnergyReelBot/1.0 (news summarizer; contact: set-your-email@example.com)"
_RETRY_STATUS = {429, 500, 502, 503, 504, 529}


def _safe(url: str) -> str:
    p = urlparse(url)
    return f"{p.netloc}{p.path}"  # never log the query string (may carry tokens)


def _retry_after(r: requests.Response) -> Optional[float]:
    v = r.headers.get("Retry-After")
    try:
        return float(v) if v else None
    except ValueError:
        return None


class Http:
    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers["User-Agent"] = UA

    def request(self, method: str, url: str, *, attempts: int = 4, raw: bool = False, **kw) -> requests.Response:
        """raw=True returns the response whatever its status (connection errors still retry);
        the caller is then responsible for interpreting API-specific error bodies."""
        kw.setdefault("timeout", self.timeout)

        def once() -> requests.Response:
            try:
                r = self.session.request(method, url, **kw)
            except (requests.Timeout, requests.ConnectionError) as e:
                raise TransientError(f"{method} {_safe(url)}: {type(e).__name__}") from e
            if raw:
                return r
            if r.status_code in _RETRY_STATUS:
                raise TransientError(f"{method} {_safe(url)} -> {r.status_code}", _retry_after(r))
            if r.status_code in (401, 403):
                raise AuthError(f"{method} {_safe(url)} -> {r.status_code}: {r.text[:200]}")
            if r.status_code >= 400:
                raise PermanentError(f"{method} {_safe(url)} -> {r.status_code}: {r.text[:300]}")
            return r

        return with_retry(once, attempts=attempts, label=f"{method} {_safe(url)}")

    def get(self, url: str, **kw) -> requests.Response:
        return self.request("GET", url, **kw)

    def post(self, url: str, **kw) -> requests.Response:
        return self.request("POST", url, **kw)
