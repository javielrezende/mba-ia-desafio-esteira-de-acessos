"""Client of the Nimbus chat (http://localhost:8100/chat).

Contract:
- POST   /chat/canais/{canal}/membros {email} + Idempotency-Key
         -> 201 new record | 200 previous record for the same key
- DELETE /chat/canais/{canal}/membros/{email} -> 204 (removes every record of the e-mail)
- GET    /chat/canais/{canal}/membros         -> {"registros": [...]}

Once-only: every POST carries a DETERMINISTIC Idempotency-Key derived from
(channel, e-mail). A retry after a 504 that recorded the member — or a node that
runs again — sends the same key and gets the previous record back (200), never a
second record. The key does not depend on the request id, so even a second
request for the same person cannot duplicate.
"""

from urllib.parse import quote

from outside.nimbus_http import CallObserver, send, unexpected
from outside.retry import with_retry

SYSTEM = "chat"


def idempotency_key(channel: str, email: str) -> str:
    return f"esteira-acessos:{channel}:{email}"


async def add_member(channel: str, email: str, observer: CallObserver | None = None) -> str:
    """Add to the channel. Returns "criado" or "ja_existia"."""
    headers = {"Idempotency-Key": idempotency_key(channel, email)}

    async def attempt(n: int) -> str:
        response = await send(
            SYSTEM, "adicionar_membro", f"{channel}:{email}", n, "POST", f"/chat/canais/{quote(channel)}/membros",
            json={"email": email}, headers=headers, observer=observer, outcomes={201: "criado", 200: "ja_existia"},
        )
        if response.status_code == 201:
            return "criado"
        if response.status_code == 200:
            return "ja_existia"
        raise unexpected(response)

    return await with_retry(attempt, f"chat add {channel}:{email}")


async def remove_member(channel: str, email: str, observer: CallObserver | None = None) -> str:
    """Remove every record of the e-mail in the channel. Returns "removido"."""

    async def attempt(n: int) -> str:
        response = await send(
            SYSTEM, "remover_membro", f"{channel}:{email}", n, "DELETE",
            f"/chat/canais/{quote(channel)}/membros/{quote(email)}", observer=observer, outcomes={204: "removido"},
        )
        if response.status_code != 204:
            raise unexpected(response)
        return "removido"

    return await with_retry(attempt, f"chat remove {channel}:{email}")


async def list_members(channel: str, observer: CallObserver | None = None) -> list[dict]:
    """Records of the channel (repeated ones included)."""

    async def attempt(n: int) -> list[dict]:
        response = await send(
            SYSTEM, "listar_membros", channel, n, "GET", f"/chat/canais/{quote(channel)}/membros", observer=observer,
        )
        if response.status_code != 200:
            raise unexpected(response)
        return response.json()["registros"]

    return await with_retry(attempt, f"chat list {channel}")
