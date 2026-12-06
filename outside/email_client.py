"""Client of the Nimbus corporate e-mail (http://localhost:8100/email).

Contract:
- POST   /email/contas {email}  -> 201 created | 409 already exists
- DELETE /email/contas/{email}  -> 204 removed | 404 not found
- GET    /email/contas          -> {"contas": [...]}

Once-only: the system itself refuses a duplicate. After a 504 that recorded the
account, the retry gets 409, which means "already there" — success, no second effect.
"""

from urllib.parse import quote

from outside.nimbus_http import CallObserver, send, unexpected
from outside.retry import with_retry

SYSTEM = "email"


async def create_account(email: str, observer: CallObserver | None = None) -> str:
    """Create the account. Returns "criado" or "ja_existia"."""

    async def attempt(n: int) -> str:
        response = await send(
            SYSTEM, "criar_conta", email, n, "POST", "/email/contas",
            json={"email": email}, observer=observer, outcomes={201: "criado", 409: "ja_existia"},
        )
        if response.status_code == 201:
            return "criado"
        if response.status_code == 409:
            return "ja_existia"
        raise unexpected(response)

    return await with_retry(attempt, f"email create {email}")


async def delete_account(email: str, observer: CallObserver | None = None) -> str:
    """Delete the account. Returns "removido" or "nao_encontrado"."""

    async def attempt(n: int) -> str:
        response = await send(
            SYSTEM, "remover_conta", email, n, "DELETE", f"/email/contas/{quote(email)}",
            observer=observer, outcomes={204: "removido", 404: "nao_encontrado"},
        )
        if response.status_code == 204:
            return "removido"
        if response.status_code == 404:
            return "nao_encontrado"
        raise unexpected(response)

    return await with_retry(attempt, f"email delete {email}")


async def list_accounts(observer: CallObserver | None = None) -> list[str]:
    """Every e-mail account."""

    async def attempt(n: int) -> list[str]:
        response = await send(SYSTEM, "listar_contas", "*", n, "GET", "/email/contas", observer=observer)
        if response.status_code != 200:
            raise unexpected(response)
        return response.json()["contas"]

    return await with_retry(attempt, "email list")
