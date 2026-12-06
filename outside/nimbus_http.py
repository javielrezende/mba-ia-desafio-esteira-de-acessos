"""One HTTP attempt to a Nimbus system, reported to an observer (audit trail).

The clients (`email_client`, `github_client`, `chat_client`, `cloud_client`) build
on `send`: it performs a single call, reports it as a `CallRecord` and turns
503/504/timeouts into `TransientError` so `with_retry` repeats the attempt.
"""

from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from env import HTTP_TIMEOUT_SECONDS, NIMBUS_SYSTEMS_URL
from outside.retry import PermanentError, TransientError

_TRANSIENT_STATUS = {500, 502, 503, 504}


@dataclass
class CallRecord:
    """One attempt to a system, as it goes to the audit trail."""

    system: str
    operation: str
    target: str
    attempt: int
    started_at: str
    finished_at: str
    status: int | None
    outcome: str
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


CallObserver = Callable[[CallRecord], Awaitable[None]]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


async def send(
    system: str,
    operation: str,
    target: str,
    attempt: int,
    method: str,
    path: str,
    *,
    observer: CallObserver | None = None,
    outcomes: dict[int, str] | None = None,
    **request_kwargs: Any,
) -> httpx.Response:
    """Perform one call and report it.

    Args:
        system: "email" | "github" | "chat" | "nuvem".
        operation: Operation name for the trail (e.g. "criar_conta").
        target: Resource touched (e.g. "risco:carla.mendes@nimbus.dev").
        attempt: Attempt number (1-based).
        method, path: HTTP method and path under NIMBUS_SYSTEMS_URL.
        observer: Async callback that receives the CallRecord.
        outcomes: Status code -> outcome label for the trail (e.g. {409: "ja_existia"}).
        request_kwargs: Passed to httpx (json, params, headers).

    Returns:
        The response for any non-transient status (the caller decides).

    Raises:
        TransientError: 5xx, timeout or connection error.
    """
    started_at = _now()
    status: int | None = None
    error: str | None = None
    response: httpx.Response | None = None
    try:
        async with httpx.AsyncClient(base_url=NIMBUS_SYSTEMS_URL, timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = await client.request(method, path, **request_kwargs)
        status = response.status_code
        if status in _TRANSIENT_STATUS:
            error = f"HTTP {status}"
    except httpx.TimeoutException:
        error = "timeout"
    except httpx.TransportError as exc:
        error = f"connection error: {exc.__class__.__name__}"

    if error is not None:
        outcome = "falha_transitoria"
    else:
        outcome = (outcomes or {}).get(status, "ok" if status and status < 400 else "erro")  # type: ignore[arg-type]

    if observer is not None:
        await observer(
            CallRecord(
                system=system,
                operation=operation,
                target=target,
                attempt=attempt,
                started_at=started_at,
                finished_at=_now(),
                status=status,
                outcome=outcome,
                error=error,
            )
        )
    if error is not None:
        raise TransientError(f"{system} {operation} {target}: {error}")
    return response  # type: ignore[return-value]


def unexpected(response: httpx.Response) -> PermanentError:
    """Error for a status the operation does not expect (no retry)."""
    return PermanentError(f"{response.request.method} {response.request.url.path}: HTTP {response.status_code} {response.text[:200]}")
