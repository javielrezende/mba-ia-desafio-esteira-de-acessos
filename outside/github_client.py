"""Client of the Nimbus internal GitHub (http://localhost:8100/github).

Contract:
- PUT    /github/times/{time}/membros/{email} -> 200 {"ja_era_membro": bool}
- DELETE /github/times/{time}/membros/{email} -> 204 (always)
- GET    /github/times/{time}/membros         -> {"membros": [...]}

Once-only: PUT and DELETE are idempotent by nature, so repeating is safe.
"""

from urllib.parse import quote

from outside.nimbus_http import CallObserver, send, unexpected
from outside.retry import with_retry

SYSTEM = "github"


def _path(team: str, email: str) -> str:
    return f"/github/times/{quote(team)}/membros/{quote(email)}"


async def add_member(team: str, email: str, observer: CallObserver | None = None) -> str:
    """Add to the team. Returns "criado" or "ja_existia"."""

    async def attempt(n: int) -> str:
        response = await send(
            SYSTEM, "adicionar_membro", f"{team}:{email}", n, "PUT", _path(team, email), observer=observer,
        )
        if response.status_code != 200:
            raise unexpected(response)
        return "ja_existia" if response.json().get("ja_era_membro") else "criado"

    return await with_retry(attempt, f"github add {team}:{email}")


async def remove_member(team: str, email: str, observer: CallObserver | None = None) -> str:
    """Remove from the team. Returns "removido" (the system does not say if it was there)."""

    async def attempt(n: int) -> str:
        response = await send(
            SYSTEM, "remover_membro", f"{team}:{email}", n, "DELETE", _path(team, email),
            observer=observer, outcomes={204: "removido"},
        )
        if response.status_code != 204:
            raise unexpected(response)
        return "removido"

    return await with_retry(attempt, f"github remove {team}:{email}")


async def list_members(team: str, observer: CallObserver | None = None) -> list[str]:
    """E-mails of the team members."""

    async def attempt(n: int) -> list[str]:
        response = await send(
            SYSTEM, "listar_membros", team, n, "GET", f"/github/times/{quote(team)}/membros", observer=observer,
        )
        if response.status_code != 200:
            raise unexpected(response)
        return response.json()["membros"]

    return await with_retry(attempt, f"github list {team}")
