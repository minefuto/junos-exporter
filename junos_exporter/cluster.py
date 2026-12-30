import asyncio
import hashlib
import math
from collections import deque
from collections.abc import Callable, Coroutine
from functools import partial

import httpx
from fastapi import Request, Response

from junos_exporter.config import Config, logger
from junos_exporter.errors import ForwardTimeoutError, UnreachableError

FORWARDED_HEADER = "x-junos-exporter-forwarded"
UNREACHABLE_HEADER = "x-junos-exporter-unreachable"
RATE_LIMIT_WINDOW = 60


def primary_host(target: str) -> str:
    return target.split(",")[0]


class Cluster:
    def __init__(self, config: Config) -> None:
        self.peers = config.peers
        self.self_ = config.cluster_self
        # Peers run uvicorn, whose keep-alive expiry would race with a reused
        # connection and look like a peer dying mid scrape.
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(None, connect=config.timeout_forward),
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=0),
            trust_env=False,
        )

    def rank(self, target: str) -> list[str]:
        host = primary_host(target)
        return sorted(
            self.peers,
            key=lambda peer: hashlib.sha256(f"{peer} {host}".encode()).digest(),
        )

    async def forward(
        self,
        request: Request,
        path: str,
        target: str,
        deadline: float,
        after_self: bool = False,
    ) -> Response | None:
        """Tries the peers ranked before this exporter, or after it.

        Returns None when none of them could answer.
        """
        if not self.peers or FORWARDED_HEADER in request.headers:
            return None
        peers = self.rank(target)
        index = peers.index(self.self_)
        for peer in peers[index + 1 :] if after_self else peers[:index]:
            logger.debug(f"Forward the request(Target: {target}, Peer: {peer})")
            try:
                async with asyncio.timeout_at(deadline):
                    response = await self.client.get(
                        f"{peer}{path}?{request.url.query}",
                        headers={FORWARDED_HEADER: "1"},
                    )
            except TimeoutError:
                logger.warning(
                    f"Peer did not respond in time(Target: {target}, Peer: {peer})"
                )
                raise ForwardTimeoutError(
                    f"Peer did not respond in time(Target: {target}, Peer: {peer})"
                ) from None
            except httpx.TransportError as err:
                logger.warning(
                    f"Could not forward the request(Target: {target}, Peer: {peer}, {err.__class__.__name__}: {err})"
                )
                continue
            if UNREACHABLE_HEADER in response.headers:
                logger.info(
                    f"Target is unreachable from the peer(Target: {target}, Peer: {peer})"
                )
                continue
            headers = {"content-type": response.headers.get("content-type", "")}
            if "retry-after" in response.headers:
                headers["retry-after"] = response.headers["retry-after"]
            return Response(
                content=response.content,
                status_code=response.status_code,
                headers=headers,
            )
        return None


class ScrapeCache:
    """Shares one scrape among concurrent requests and keeps it for the ttl."""

    def __init__(self, ttl: int) -> None:
        self.ttl = ttl
        self.tasks: dict[tuple[str, ...], asyncio.Task[str]] = {}

    async def get(
        self, key: tuple[str, ...], scrape: Callable[[], Coroutine[None, None, str]]
    ) -> str:
        task = self.tasks.get(key)
        if task is None:
            expires_at = asyncio.get_running_loop().time() + self.ttl
            task = asyncio.create_task(scrape())
            self.tasks[key] = task
            task.add_done_callback(partial(self._on_done, key, expires_at))
        else:
            logger.debug(
                f"{'Return the cached' if task.done() else 'Wait for the running'} scrape(Target: {key[0]})"
            )
        # shielded so that one disconnected client does not cancel the others
        return await asyncio.shield(task)

    def _on_done(
        self, key: tuple[str, ...], expires_at: float, task: asyncio.Task[str]
    ) -> None:
        loop = asyncio.get_running_loop()
        if (
            task.cancelled()
            or isinstance(task.exception(), UnreachableError)
            or expires_at <= loop.time()
        ):
            del self.tasks[key]
        else:
            loop.call_at(expires_at, self.tasks.pop, key)


class RateLimiter:
    """Limits the accesses to each target within a sliding window."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.accesses: dict[str, deque[float]] = {}

    def acquire(self, target: str) -> int:
        """Returns the seconds to wait, or 0 when the access is allowed."""
        if not self.limit:
            return 0
        now = asyncio.get_running_loop().time()
        # targets are client input, so idle ones must not pile up
        for host, times in list(self.accesses.items()):
            while times and times[0] <= now - RATE_LIMIT_WINDOW:
                times.popleft()
            if not times:
                del self.accesses[host]
        times = self.accesses.setdefault(primary_host(target), deque())
        if len(times) >= self.limit:
            return math.ceil(times[0] + RATE_LIMIT_WINDOW - now)
        times.append(now)
        return 0
