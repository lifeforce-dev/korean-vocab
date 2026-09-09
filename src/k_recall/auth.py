"""Explicit owner credentials and bounded single-process failure windows."""

import hashlib
import logging
import math
import re
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, Request

from k_recall.config import Settings

__all__ = ["FailureLimiter", "require_owner", "token_digest"]

logger = logging.getLogger(__name__)


def token_digest(token: str) -> str:
    """Hash a randomly generated machine token, never a password."""
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class FailureLimiter:
    """Retain at most 1000 peers and 1000 failures in a 60-second window."""

    _clock: Callable[[], float]
    _peers: OrderedDict[str, deque[float]]
    _failures: deque[float]

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._peers = OrderedDict()
        self._failures = deque(maxlen=1000)

    @property
    def peer_count(self) -> int:
        """Expose retained peer count for deployment monitoring."""
        return len(self._peers)

    def retry_after(self, peer: str) -> int:
        """Expire old failures and return seconds until both limits permit auth."""
        now = self._clock()
        cutoff = now - 60
        while self._failures and self._failures[0] <= cutoff:
            self._failures.popleft()
        for source, failures in list(self._peers.items()):
            while failures and failures[0] <= cutoff:
                failures.popleft()
            if not failures:
                del self._peers[source]
        peer_failures = self._peers.get(peer)
        deadlines: list[float] = []
        if peer_failures is not None and len(peer_failures) >= 20:
            deadlines.append(peer_failures[0] + 60)
        if len(self._failures) >= 1000:
            deadlines.append(self._failures[0] + 60)
        return max(1, math.ceil(max(deadlines) - now)) if deadlines else 0

    def record_failure(self, peer: str) -> None:
        """Record a denied credential after retry_after permits the attempt."""
        now = self._clock()
        if peer not in self._peers:
            if len(self._peers) >= 1000:
                self._peers.popitem(last=False)
            self._peers[peer] = deque(maxlen=20)
        self._peers.move_to_end(peer)
        self._peers[peer].append(now)
        self._failures.append(now)

    def record_success(self, peer: str) -> None:
        """Clear this peer; global failures expire only with the window."""
        self._peers.pop(peer, None)


def _auth_settings(request: Request) -> Settings:
    settings = request.app.state.settings
    if not isinstance(settings, Settings):
        raise HTTPException(503, "owner authentication is unavailable")
    return settings


def _failure_limiter(request: Request) -> FailureLimiter:
    limiter = request.app.state.auth_limiter
    if not isinstance(limiter, FailureLimiter):
        raise HTTPException(503, "owner authentication is unavailable")
    return limiter


async def require_owner(
    request: Request,
    settings: Annotated[Settings, Depends(_auth_settings)],
    limiter: Annotated[FailureLimiter, Depends(_failure_limiter)],
) -> None:
    """Authenticate only one well-formed Authorization header before body reads."""
    configured = settings.publish_token_sha256
    digest = configured.get_secret_value() if configured is not None else ""
    if re.fullmatch(r"[0-9a-fA-F]{64}", digest) is None:
        raise HTTPException(503, "owner authentication is unavailable")
    peer = request.client.host if request.client is not None else "unknown"
    retry_after = limiter.retry_after(peer)
    if retry_after:
        logger.warning("Owner authentication limited for source %s", peer)
        raise HTTPException(
            429,
            "authentication attempts exceeded",
            headers={"Retry-After": str(retry_after)},
        )

    headers = request.headers.getlist("authorization")
    match = (
        re.fullmatch(r"(?i:Bearer) ([A-Za-z0-9._~+/-]+=*)", headers[0])
        if len(headers) == 1 and len(headers[0]) <= 1024
        else None
    )
    if match is None or not secrets.compare_digest(
        token_digest(match[1]), digest.lower()
    ):
        limiter.record_failure(peer)
        logger.info("Owner authentication failed for source %s", peer)
        raise HTTPException(
            401, "owner credentials required", headers={"WWW-Authenticate": "Bearer"}
        )
    limiter.record_success(peer)
    logger.info("Owner authentication succeeded for source %s", peer)
