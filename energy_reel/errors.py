"""Error taxonomy and retry helper.

TransientError  -> worth retrying (timeouts, 429, 5xx)
PermanentError  -> retrying will not help (bad request, bad credentials)
QualityGateFailed / StoryRejected -> content did not meet our bar; never "fix" by lowering it
"""
from __future__ import annotations

import logging
import random
import time
from typing import Callable, Optional, Tuple, Type, TypeVar

log = logging.getLogger("energy_reel")

T = TypeVar("T")


class PipelineError(Exception):
    pass


class TransientError(PipelineError):
    def __init__(self, msg: str, retry_after: Optional[float] = None):
        super().__init__(msg)
        self.retry_after = retry_after


class PermanentError(PipelineError):
    pass


class AuthError(PermanentError):
    pass


class QualityGateFailed(PipelineError):
    """Generated content failed a programmatic or LLM quality check."""

    def __init__(self, msg: str, issues: Optional[list] = None):
        super().__init__(msg)
        self.issues = issues or []


class StoryRejected(PipelineError):
    """The candidate story could not be verified well enough to publish."""


def with_retry(
    fn: Callable[[], T],
    *,
    attempts: int = 4,
    base: float = 2.0,
    cap: float = 60.0,
    retry_on: Tuple[Type[BaseException], ...] = (TransientError,),
    label: str = "operation",
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Exponential backoff with jitter; honours Retry-After when the error carries one."""
    last: Optional[BaseException] = None
    for i in range(1, attempts + 1):
        try:
            return fn()
        except retry_on as e:  # type: ignore[misc]
            last = e
            if i == attempts:
                break
            delay = min(cap, base**i) * (0.5 + random.random() / 2)
            hint = getattr(e, "retry_after", None)
            if hint:
                delay = max(delay, min(float(hint), cap * 2))
            log.warning("%s failed (%s); retry %d/%d in %.1fs", label, e, i, attempts - 1, delay)
            sleep(delay)
    assert last is not None
    raise last
