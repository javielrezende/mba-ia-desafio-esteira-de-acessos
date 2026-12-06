"""Client of the Nimbus cloud (http://localhost:8100/nuvem).

Contract:
- POST   /nuvem/papeis {email, papel} -> 201 new assignment (own id) — EVERY call
- GET    /nuvem/papeis?email=...      -> {"atribuicoes": [{id, email, papel, ...}]}
- DELETE /nuvem/papeis/{id}           -> 204 removed | 404 not found

Once-only: the cloud duplicates and has no idempotency key, so EVERY attempt to
assign a role first lists the person's assignments and only posts when the role
is absent. A 504 that recorded the assignment is caught by the next attempt's
listing, which finds it and stops. Reads are never affected by failure modes.
"""

from urllib.parse import quote

from outside.nimbus_http import CallObserver, send, unexpected
from outside.retry import with_retry

SYSTEM = "nuvem"


async def _list(email: str, attempt: int, observer: CallObserver | None) -> list[dict]:
    response = await send(
        SYSTEM, "listar_atribuicoes", email, attempt, "GET", "/nuvem/papeis", params={"email": email},
        observer=observer,
    )
    if response.status_code != 200:
        raise unexpected(response)
    return response.json()["atribuicoes"]


async def list_assignments(email: str, observer: CallObserver | None = None) -> list[dict]:
    """The person's role assignments."""
    return await with_retry(lambda n: _list(email, n, observer), f"cloud list {email}")


async def assign_role(email: str, role: str, observer: CallObserver | None = None) -> str:
    """Assign the role unless already assigned. Returns "criado" or "ja_existia"."""

    async def attempt(n: int) -> str:
        if any(a["papel"] == role for a in await _list(email, n, observer)):
            return "ja_existia"
        response = await send(
            SYSTEM, "atribuir_papel", f"{email}:{role}", n, "POST", "/nuvem/papeis",
            json={"email": email, "papel": role}, observer=observer, outcomes={201: "criado"},
        )
        if response.status_code != 201:
            raise unexpected(response)
        return "criado"

    return await with_retry(attempt, f"cloud assign {email}:{role}")


async def remove_assignment(assignment_id: str, observer: CallObserver | None = None) -> str:
    """Remove one assignment. Returns "removido" or "nao_encontrado"."""

    async def attempt(n: int) -> str:
        response = await send(
            SYSTEM, "remover_atribuicao", assignment_id, n, "DELETE", f"/nuvem/papeis/{quote(assignment_id)}",
            observer=observer, outcomes={204: "removido", 404: "nao_encontrado"},
        )
        if response.status_code == 204:
            return "removido"
        if response.status_code == 404:
            return "nao_encontrado"
        raise unexpected(response)

    return await with_retry(attempt, f"cloud remove {assignment_id}")
