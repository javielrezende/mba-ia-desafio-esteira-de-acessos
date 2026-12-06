"""Access operations of one system, driven by the idempotency ledger (guarantee 3).

Every grant or revocation goes through `run_operation`:

1. the ledger row `(request, system, resource, action)` is read or created;
2. a row already DONE is skipped — a node that runs again never repeats an effect;
3. otherwise the client call runs (it retries transient failures itself, and each
   client is written so that a repeated attempt has no second effect);
4. the outcome is written to the ledger and to the audit trail.

Every HTTP attempt is also written to the trail by `call_observer` (system,
operation, target, attempt, start/end time, status and outcome).

Within one system the operations run one after the other; the four systems run in
parallel branches of the workflow graph (guarantee 4).
"""

import logging
from collections.abc import Awaitable, Callable

from pydantic import BaseModel, Field

from db import repo
from db.models import AccessAction, OperationStatus, System
from outside import chat_client, cloud_client, email_client, github_client
from outside.nimbus_http import CallObserver, CallRecord
from outside.retry import PermanentError, RetriesExhausted

logger = logging.getLogger(__name__)

# Results that mean "the person no longer has it" without a removal of ours.
_NOT_REMOVED = {"nao_encontrado"}


class OperationResult(BaseModel):
    system: System = Field(description="System of the operation.")
    resource: str = Field(description="Resource (team, channel, role, e-mail account).")
    action: AccessAction = Field(description="criar or revogar.")
    result: str | None = Field(default=None, description="criado, ja_existia, removido, nao_encontrado...")
    error: str | None = Field(default=None, description="Why it failed, when it failed.")
    skipped: bool = Field(default=False, description="Already DONE in the ledger: no call was made.")

    @property
    def failed(self) -> bool:
        return self.error is not None


class SystemOutcome(BaseModel):
    """Output of one provisioning/revocation branch (one system)."""

    system: System = Field(description="System handled by the branch.")
    operations: list[OperationResult] = Field(default_factory=list)

    @property
    def failed(self) -> list[OperationResult]:
        return [operation for operation in self.operations if operation.failed]


def call_observer(request_id: str) -> CallObserver:
    """Write every HTTP attempt to the request's audit trail."""

    async def observe(record: CallRecord) -> None:
        await repo.add_audit_entry(request_id, "chamada_sistema", record.as_dict())

    return observe


async def run_operation(
    request_id: str,
    system: System,
    resource: str,
    action: AccessAction,
    call: Callable[[], Awaitable[str]],
    *,
    sensitive: bool = False,
) -> OperationResult:
    """Run one access operation at most once per request (ledger).

    Args:
        request_id: Request that owns the operation.
        system, resource, action: Ledger key.
        call: The client call; returns the outcome label ("criado", "removido"...).
        sensitive: Whether the access is sensitive (for the ledger and the trail).

    Returns:
        The outcome. A failure (retries exhausted, unexpected answer) is returned,
        not raised: the branch finishes and the final node marks the request `falhou`.
    """
    operation = await repo.get_or_create_access_operation(request_id, system, resource, action, sensitive)
    if operation.status == OperationStatus.DONE:
        return OperationResult(system=system, resource=resource, action=action, result=operation.result, skipped=True)

    operation.attempts += 1
    try:
        result = await call()
    except (RetriesExhausted, PermanentError) as error:
        logger.error("%s %s %s failed: %s", system.value, action.value, resource, error)
        operation.status = OperationStatus.FAILED
        operation.error = str(error)
        await repo.update_access_operation(operation)
        outcome = OperationResult(system=system, resource=resource, action=action, error=str(error))
        await repo.add_audit_entry(request_id, "operacao_acesso", _audit_detail(outcome, sensitive))
        return outcome

    operation.status = OperationStatus.DONE
    operation.result = result
    operation.error = None
    await repo.update_access_operation(operation)
    outcome = OperationResult(system=system, resource=resource, action=action, result=result)
    await repo.add_audit_entry(request_id, "operacao_acesso", _audit_detail(outcome, sensitive))
    return outcome


def _audit_detail(outcome: OperationResult, sensitive: bool) -> dict:
    return {
        "sistema": outcome.system.value,
        "recurso": outcome.resource,
        "acao": outcome.action.value,
        "sensivel": sensitive,
        "resultado": outcome.result,
        "erro": outcome.error,
    }


# --------------------------------------------------------------------------- #
# Admission                                                                    #
# --------------------------------------------------------------------------- #
async def grant(request_id: str, system: System, resource: str, email: str, *, sensitive: bool = False) -> OperationResult:
    """Grant one access of the policy to `email`."""
    observer = call_observer(request_id)
    calls: dict[System, Callable[[], Awaitable[str]]] = {
        System.EMAIL: lambda: email_client.create_account(email, observer),
        System.GITHUB: lambda: github_client.add_member(resource, email, observer),
        System.CHAT: lambda: chat_client.add_member(resource, email, observer),
        System.CLOUD: lambda: cloud_client.assign_role(email, resource, observer),
    }
    return await run_operation(request_id, system, resource, AccessAction.GRANT, calls[system], sensitive=sensitive)


# --------------------------------------------------------------------------- #
# Termination                                                                  #
# --------------------------------------------------------------------------- #
async def revoke_email(request_id: str, email: str) -> SystemOutcome:
    """Delete the account (404 = already gone)."""
    observer = call_observer(request_id)
    result = await run_operation(
        request_id, System.EMAIL, email, AccessAction.REVOKE, lambda: email_client.delete_account(email, observer)
    )
    return SystemOutcome(system=System.EMAIL, operations=[result])


async def revoke_github(request_id: str, email: str, teams: list[str]) -> SystemOutcome:
    """Remove `email` from every team of the policy where it is a member.

    Reads are not affected by the failure modes, so listing first avoids a write
    (~800 ms) on teams the person never was in; the DELETE is idempotent anyway.
    """
    observer = call_observer(request_id)
    outcome = SystemOutcome(system=System.GITHUB)
    for team in teams:
        try:
            members = await github_client.list_members(team, observer)
        except (RetriesExhausted, PermanentError) as error:
            outcome.operations.append(_listing_failure(System.GITHUB, team, error))
            continue
        if email not in members:
            continue
        outcome.operations.append(
            await run_operation(
                request_id, System.GITHUB, team, AccessAction.REVOKE,
                lambda team=team: github_client.remove_member(team, email, observer),
            )
        )
    return outcome


async def revoke_chat(request_id: str, email: str, channels: list[str]) -> SystemOutcome:
    """Remove every record of `email` from every channel of the policy where it appears."""
    observer = call_observer(request_id)
    outcome = SystemOutcome(system=System.CHAT)
    for channel in channels:
        try:
            records = await chat_client.list_members(channel, observer)
        except (RetriesExhausted, PermanentError) as error:
            outcome.operations.append(_listing_failure(System.CHAT, channel, error))
            continue
        if not any(record.get("email") == email for record in records):
            continue
        outcome.operations.append(
            await run_operation(
                request_id, System.CHAT, channel, AccessAction.REVOKE,
                lambda channel=channel: chat_client.remove_member(channel, email, observer),
            )
        )
    return outcome


def cloud_resource(role: str, assignment_id: str) -> str:
    """Ledger resource of one cloud assignment: the same role may be assigned twice."""
    return f"{role}#{assignment_id}"


async def revoke_cloud(request_id: str, email: str) -> SystemOutcome:
    """Remove every role assignment listed for `email`, then list again to confirm."""
    observer = call_observer(request_id)
    outcome = SystemOutcome(system=System.CLOUD)
    try:
        assignments = await cloud_client.list_assignments(email, observer)
        for assignment in assignments:
            outcome.operations.append(
                await run_operation(
                    request_id, System.CLOUD, cloud_resource(assignment["papel"], assignment["id"]),
                    AccessAction.REVOKE,
                    lambda assignment_id=assignment["id"]: cloud_client.remove_assignment(assignment_id, observer),
                )
            )
        left = await cloud_client.list_assignments(email, observer)
    except (RetriesExhausted, PermanentError) as error:
        outcome.operations.append(_listing_failure(System.CLOUD, email, error))
        return outcome
    if left:
        outcome.operations.append(
            OperationResult(
                system=System.CLOUD, resource=email, action=AccessAction.REVOKE,
                error=f"assignments still listed after removal: {[a['id'] for a in left]}",
            )
        )
    return outcome


def _listing_failure(system: System, resource: str, error: Exception) -> OperationResult:
    logger.error("%s listing %s failed: %s", system.value, resource, error)
    return OperationResult(system=system, resource=resource, action=AccessAction.REVOKE, error=f"listing failed: {error}")


async def accesses_summary(request_id: str) -> dict[str, list[str]]:
    """`acessos` of the API: what this request created and revoked, from the ledger.

    `criados` counts every DONE grant, `ja_existia` included: after a 504 that
    recorded the effect, the retry finds it already there — it was created by this
    request. `revogados` counts only actual removals ("sistema:recurso").
    """
    created: list[str] = []
    revoked: list[str] = []
    for operation in await repo.list_access_operations(request_id):
        if operation.status != OperationStatus.DONE:
            continue
        label = f"{operation.system.value}:{operation.resource.split('#', 1)[0]}"
        if operation.action == AccessAction.GRANT:
            created.append(label)
        elif operation.result not in _NOT_REMOVED:
            revoked.append(label)
    return {"criados": created, "revogados": revoked}
