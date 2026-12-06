"""Deterministic nodes of the access pipeline.

The extractor agent only reads the HR text. Everything else is code: the
directory check (through the MCP server), the questions to HR, the e-mail
address, the access list (from `dados/politica.json`), the approval gate, the
parallel provisioning/revocation and the outcome of the request.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from google.adk import Context, Event
from google.adk.events import EventActions, RequestInput
from google.adk.workflow import node
from pydantic import BaseModel, Field, ValidationError

from agents.access_pipeline import operations
from agents.access_pipeline.operations import OperationResult, SystemOutcome
from agents.access_pipeline.agents.request_extractor.agent import (
    CatalogRole,
    HrAnswer,
    RequestExtractorInput,
    RequestExtractorOutput,
)
from db import repo
from db.models import (
    PendingKind,
    PendingModel,
    RequestKind,
    RequestModel,
    RequestStatus,
    StructuredRequest,
    System,
)
from mcp_clients import directory_mcp
from policy.access_policy import UnknownPolicyKey, compute_admission_accesses, termination_scope
from policy.email_address import build_email

logger = logging.getLogger(__name__)

# State keys (seeded by the driver/API when the session is created, or by the nodes).
REQUEST_ID_KEY = "request_id"
HR_ANSWERS_KEY = "hr_answers"
ADMISSION_PLAN_KEY = "admission_plan"

# Response expected for a question to HR (contract: {"texto": "..."}).
HR_ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"texto": {"type": "string"}},
    "required": ["texto"],
}

# Response expected for an approval (contract: {"aprovado": true|false}).
APPROVAL_SCHEMA = {
    "type": "object",
    "properties": {"aprovado": {"type": "boolean"}},
    "required": ["aprovado"],
}

_SYSTEM_LABELS = {
    System.EMAIL: "e-mail",
    System.GITHUB: "time do GitHub",
    System.CHAT: "canal do chat",
    System.CLOUD: "papel na nuvem",
}


# --------------------------------------------------------------------------- #
# Models passed between nodes                                                  #
# --------------------------------------------------------------------------- #
class Manager(BaseModel):
    nome: str = Field(description="Team manager name, from the directory.")
    email: str = Field(description="Team manager e-mail, from the directory.")


class HrQuestion(BaseModel):
    message: str = Field(description="Question to HR, in pt-BR.")
    problems: list[str] = Field(default_factory=list, description="Fields that are missing or invalid.")


class CheckedRequest(BaseModel):
    """Request whose data was confirmed in the directory (MCP)."""

    kind: RequestKind = Field(description="admissao or desligamento.")
    person: str = Field(description="Full name of the person.")
    email: str = Field(description="Corporate e-mail (computed on admission, from the directory on termination).")
    team: str | None = Field(default=None, description="Directory team id (admission).")
    team_name: str | None = Field(default=None, description="Directory team name (admission).")
    manager: Manager | None = Field(default=None, description="Manager of the team (admission).")
    role: str | None = Field(default=None, description="Directory role id (admission).")
    level: str | None = Field(default=None, description="Directory level id (admission).")


class PlannedAccess(BaseModel):
    system: System = Field(description="System that holds the resource.")
    resource: str = Field(description="Team, channel, role or the e-mail address itself.")
    sensitive: bool = Field(default=False, description="Needs the team manager's approval.")


class AdmissionPlan(BaseModel):
    """Accesses of a new person, computed by the policy (never by the model)."""

    person: str = Field(description="Full name.")
    email: str = Field(description="Corporate e-mail.")
    team: str = Field(description="Directory team id.")
    team_name: str = Field(description="Directory team name.")
    level: str = Field(description="Directory level id.")
    manager: Manager | None = Field(default=None, description="Team manager (approves the sensitive accesses).")
    accesses: list[PlannedAccess] = Field(default_factory=list)

    def for_system(self, system: System, *, sensitive: bool) -> list[PlannedAccess]:
        return [a for a in self.accesses if a.system == system and a.sensitive == sensitive]

    def sensitive(self) -> list[PlannedAccess]:
        return [a for a in self.accesses if a.sensitive]


class SensitiveOutcome(BaseModel):
    """Output of the sensitive branch."""

    approved: bool | None = Field(default=None, description="Manager decision; None when nothing was sensitive.")
    operations: list[OperationResult] = Field(default_factory=list)


class TerminationPlan(BaseModel):
    """What a termination revokes (guarantee 5)."""

    person: str = Field(description="Full name, from the directory.")
    email: str = Field(description="Corporate e-mail, from the directory.")
    github_teams: list[str] = Field(description="Every GitHub team that appears in the policy.")
    chat_channels: list[str] = Field(description="Every chat channel that appears in the policy.")


# --------------------------------------------------------------------------- #
# Helpers                                                                      #
# --------------------------------------------------------------------------- #
async def _extractor_input(request: RequestModel, hr_answers: list[dict[str, str]]) -> RequestExtractorInput:
    """Input of the extractor: HR text, previous answers and the directory catalog (MCP)."""
    catalog = await directory_mcp.list_roles()
    return RequestExtractorInput(
        request_text=request.text,
        hr_answers=[HrAnswer(**item) for item in hr_answers],
        role_catalog=[CatalogRole(id=role["id"], nome=role["nome"]) for role in catalog["cargos"]],
        level_catalog=list(catalog["niveis"]),
    )


def _parse_extraction(node_input: Any) -> RequestExtractorOutput:
    """Extractor output as a model; an empty or invalid answer counts as 'nothing read'."""
    if isinstance(node_input, RequestExtractorOutput):
        return node_input
    if isinstance(node_input, dict):
        try:
            return RequestExtractorOutput.model_validate(node_input)
        except ValidationError:
            logger.warning("Extractor output did not match the schema: %s", node_input)
    return RequestExtractorOutput()


def _listing(values: list[str]) -> str:
    return ", ".join(values[:-1]) + f" e {values[-1]}" if len(values) > 1 else "".join(values)


async def _check_admission(
    extraction: RequestExtractorOutput, person: str
) -> tuple[CheckedRequest | None, list[str], list[str]]:
    """Check team, role and level in the directory (MCP).

    Returns:
        (checked request or None, questions in pt-BR, names of the problem fields).
    """
    questions: list[str] = []
    problems: list[str] = []

    try:
        email = build_email(person)
    except ValueError:
        questions.append(f"Qual é o nome completo (nome e sobrenome) de {person}?")
        problems.append("pessoa")
        email = ""

    team = await directory_mcp.get_team(extraction.team) if extraction.team else None
    if not extraction.team:
        questions.append(f"Qual é o time de {person}?")
        problems.append("time")
    elif team is None:
        teams = [item["nome"] for item in await directory_mcp.list_teams()]
        questions.append(
            f'O time "{extraction.team}" não existe no diretório (times: {_listing(teams)}). '
            f"Qual é o time de {person}?"
        )
        problems.append("time")

    catalog = await directory_mcp.list_roles()
    role_ids = {role["id"] for role in catalog["cargos"]}
    if extraction.role not in role_ids:
        role_names = [role["nome"] for role in catalog["cargos"]]
        written = extraction.role_mentioned or extraction.role
        if written:
            questions.append(
                f'O cargo "{written}" não existe no diretório (cargos: {_listing(role_names)}). '
                f"Qual é o cargo de {person}?"
            )
        else:
            questions.append(f"Qual é o cargo de {person}?")
        problems.append("cargo")

    if extraction.level not in catalog["niveis"]:
        written = extraction.level_mentioned or extraction.level
        if written:
            questions.append(
                f'O nível "{written}" não existe no diretório (níveis: {_listing(list(catalog["niveis"]))}). '
                f"Qual é o nível de {person}?"
            )
        else:
            questions.append(f"Qual é o nível de {person}?")
        problems.append("nivel")

    if questions or team is None:
        return None, questions, problems

    return (
        CheckedRequest(
            kind=RequestKind.ADMISSION,
            person=person,
            email=email,
            team=team["id"],
            team_name=team["nome"],
            manager=Manager(**team["gestor"]),
            role=extraction.role,
            level=extraction.level,
        ),
        [],
        [],
    )


async def _check_termination(person: str) -> tuple[CheckedRequest | None, list[str], list[str]]:
    """The person must be an active employee in the directory (MCP)."""
    employee = await directory_mcp.get_employee(person)
    if employee is None:
        return (
            None,
            [
                f'Não encontrei "{person}" entre os colaboradores ativos do diretório. '
                "Qual é o nome completo ou o e-mail corporativo da pessoa a desligar?"
            ],
            ["pessoa"],
        )
    return CheckedRequest(kind=RequestKind.TERMINATION, person=employee["nome"], email=employee["email"]), [], []


# --------------------------------------------------------------------------- #
# Nodes                                                                        #
# --------------------------------------------------------------------------- #
@node
async def prepare_request_node(ctx: Context, request_id: str):
    """Load the request and hand the HR text + directory catalog to the extractor."""
    request = await repo.get_request(request_id)
    if not request:
        return Event(message=f"Request {request_id} not found.")  # type: ignore

    ctx.state[HR_ANSWERS_KEY] = []
    return Event(output=await _extractor_input(request, []))


@node
async def triage_request_node(request_id: str, node_input: Any):
    """Check the extracted request in the directory and route it.

    Routes:
    - `ask_hr`: something is missing or does not exist in the directory;
    - `admission` / `termination`: the request is complete and checked.

    The extracted request is written here (to the request row and the audit
    trail): the agent's output does not reach plugins as a node output.
    """
    request = await repo.get_request(request_id)
    if not request:
        return Event(message=f"Request {request_id} not found.")  # type: ignore

    extraction = _parse_extraction(node_input)
    await repo.add_audit_entry(request_id, "pedido_extraido", extraction.model_dump())

    person = (extraction.person or "").strip()
    checked: CheckedRequest | None = None
    if extraction.kind is None or not person:
        questions, problems = [], []
        if extraction.kind is None:
            questions.append("O pedido é uma admissão ou um desligamento?")
            problems.append("tipo")
        if not person:
            questions.append("Qual é o nome completo da pessoa?")
            problems.append("pessoa")
    elif extraction.kind == RequestKind.ADMISSION.value:
        checked, questions, problems = await _check_admission(extraction, person)
    else:
        checked, questions, problems = await _check_termination(person)

    if checked is None:
        request.structured = StructuredRequest(
            kind=RequestKind(extraction.kind) if extraction.kind else None,
            person=person or None,
            team=extraction.team,
            role=extraction.role,
            level=extraction.level,
        )
        await repo.update_request(request)
        return Event(
            actions=EventActions(route="ask_hr"),
            output=HrQuestion(message=" ".join(questions), problems=problems),
        )

    request.structured = StructuredRequest(
        kind=checked.kind, person=checked.person, team=checked.team, role=checked.role, level=checked.level
    )
    request.person_email = checked.email
    await repo.update_request(request)
    await repo.add_audit_entry(request_id, "pedido_conferido", checked.model_dump(mode="json"))

    route = "admission" if checked.kind == RequestKind.ADMISSION else "termination"
    return Event(actions=EventActions(route=route), output=checked)


@node
async def await_hr_input_node(request_id: str, node_input: HrQuestion):
    """PAUSE until HR answers the question.

    The pending item is written BEFORE the pause and its id is the interrupt id,
    so the API finds the pending question in the database and in the session.
    """
    request = await repo.get_request(request_id)
    if not request:
        return Event(message=f"Request {request_id} not found.")  # type: ignore

    pending = await repo.create_pending(
        PendingModel(request_id=request_id, kind=PendingKind.MISSING_DATA, message=node_input.message)
    )
    request.status = RequestStatus.AWAITING_RESPONSE
    request.current_pending_id = pending.id
    await repo.update_request(request)
    await repo.add_audit_entry(
        request_id,
        "pergunta_rh",
        {"pendencia_id": pending.id, "mensagem": pending.message, "campos": node_input.problems},
    )

    return RequestInput(
        interrupt_id=pending.id,
        message=pending.message,
        payload={"tipo": PendingKind.MISSING_DATA.value, "pendencia_id": pending.id},
        response_schema=HR_ANSWER_SCHEMA,
    )


@node
async def record_hr_answer_node(ctx: Context, request_id: str, node_input: Any):
    """Record HR's answer and send the request back to the extractor."""
    request = await repo.get_request(request_id)
    if not request:
        return Event(message=f"Request {request_id} not found.")  # type: ignore

    answer = node_input if isinstance(node_input, dict) else {"texto": str(node_input or "")}
    text = str(answer.get("texto") or "").strip()

    pending = await repo.get_pending(request.current_pending_id) if request.current_pending_id else None
    question = pending.message if pending else ""
    if pending and pending.answered_at is None:
        pending.answer = answer
        pending.answered_at = datetime.now(timezone.utc)
        await repo.update_pending(pending)

    request.status = RequestStatus.PROCESSING
    request.current_pending_id = None
    await repo.update_request(request)
    await repo.add_audit_entry(
        request_id, "resposta_rh", {"pendencia_id": pending.id if pending else None, "resposta": answer}
    )

    hr_answers = [*ctx.state.get(HR_ANSWERS_KEY, []), HrAnswer(question=question, answer=text).model_dump()]
    ctx.state[HR_ANSWERS_KEY] = hr_answers
    return Event(output=await _extractor_input(request, hr_answers))




# --------------------------------------------------------------------------- #
# Admission: plan, parallel provisioning, approval gate                        #
# --------------------------------------------------------------------------- #
@node
async def plan_admission_node(request_id: str, node_input: CheckedRequest):
    """Accesses of the new person, computed by the policy in code (guarantee 1).

    Routes:
    - `provision`: fan-out to the four system branches + the approval gate;
    - `invalid`: the team or level is not in the policy file (nothing is created).

    The plan also goes to the state: the sensitive branch reads it after the pause.
    """
    try:
        accesses = compute_admission_accesses(node_input.team or "", node_input.level or "", node_input.email)
    except UnknownPolicyKey as error:
        return Event(actions=EventActions(route="invalid"), output=str(error))

    plan = AdmissionPlan(
        person=node_input.person,
        email=node_input.email,
        team=node_input.team or "",
        team_name=node_input.team_name or node_input.team or "",
        level=node_input.level or "",
        manager=node_input.manager,
        accesses=[PlannedAccess(system=a.system, resource=a.resource, sensitive=a.sensitive) for a in accesses],
    )
    await repo.add_audit_entry(
        request_id,
        "plano_admissao",
        {
            "email": plan.email,
            "gestor": plan.manager.model_dump() if plan.manager else None,
            "acessos": [access.as_dict() for access in accesses],
        },
    )
    return Event(
        actions=EventActions(route="provision", state_delta={ADMISSION_PLAN_KEY: plan.model_dump(mode="json")}),
        output=plan,
    )


async def _provision_system(request_id: str, plan: AdmissionPlan, system: System) -> SystemOutcome:
    """Grant the NON-sensitive accesses of one system, one after the other."""
    outcome = SystemOutcome(system=system)
    for access in plan.for_system(system, sensitive=False):
        outcome.operations.append(await operations.grant(request_id, system, access.resource, plan.email))
    return outcome


@node
async def provision_email_node(request_id: str, node_input: AdmissionPlan):
    """Parallel branch: corporate e-mail account."""
    return Event(output=await _provision_system(request_id, node_input, System.EMAIL))


@node
async def provision_github_node(request_id: str, node_input: AdmissionPlan):
    """Parallel branch: non-sensitive GitHub teams."""
    return Event(output=await _provision_system(request_id, node_input, System.GITHUB))


@node
async def provision_chat_node(request_id: str, node_input: AdmissionPlan):
    """Parallel branch: chat channels."""
    return Event(output=await _provision_system(request_id, node_input, System.CHAT))


@node
async def provision_cloud_node(request_id: str, node_input: AdmissionPlan):
    """Parallel branch: non-sensitive cloud roles."""
    return Event(output=await _provision_system(request_id, node_input, System.CLOUD))


@node
async def approval_gate_node(node_input: AdmissionPlan):
    """Deterministic gate (guarantee 2): does the profile have a sensitive access?

    Routes:
    - `await`: ask the team manager;
    - `skip`: nothing sensitive; the sensitive branch closes at once so the join
      always gets its five inputs.
    """
    if node_input.sensitive():
        return Event(actions=EventActions(route="await"), output=node_input)
    return Event(actions=EventActions(route="skip"))


def _approval_message(plan: AdmissionPlan) -> str:
    items = [f"{_SYSTEM_LABELS[a.system]} {a.resource}" for a in plan.sensitive()]
    manager = f"{plan.manager.nome} ({plan.manager.email})" if plan.manager else "gestor do time"
    return (
        f"Aprovação necessária: {plan.person} ({plan.team_name}, nível {plan.level}) receberá os acessos "
        f"sensíveis {_listing(items)}. Gestor responsável: {manager}. "
        'Responda {"aprovado": true} para aprovar ou {"aprovado": false} para recusar. '
        "Os demais acessos são criados sem esperar esta decisão."
    )


@node
async def await_manager_approval_node(request_id: str, node_input: AdmissionPlan):
    """PAUSE this branch only until the team manager decides.

    The sibling branches keep provisioning the non-sensitive accesses. The pending
    item (manager + sensitive accesses) is written BEFORE the pause; its id is the
    interrupt id. If the body runs again, the open approval is reused.
    """
    request = await repo.get_request(request_id)
    if not request:
        return Event(message=f"Request {request_id} not found.")  # type: ignore

    pending = next(
        (
            item
            for item in await repo.list_pendings(request_id)
            if item.kind == PendingKind.APPROVAL and item.answered_at is None
        ),
        None,
    )
    if pending is None:
        pending = await repo.create_pending(
            PendingModel(
                request_id=request_id,
                kind=PendingKind.APPROVAL,
                message=_approval_message(node_input),
                manager_name=node_input.manager.nome if node_input.manager else None,
                manager_email=node_input.manager.email if node_input.manager else None,
                sensitive_accesses=[{"sistema": a.system.value, "recurso": a.resource} for a in node_input.sensitive()],
            )
        )
        await repo.add_audit_entry(
            request_id,
            "pedido_aprovacao",
            {
                "pendencia_id": pending.id,
                "gestor": {"nome": pending.manager_name, "email": pending.manager_email},
                "acessos_sensiveis": pending.sensitive_accesses,
            },
        )
    request.status = RequestStatus.AWAITING_RESPONSE
    request.current_pending_id = pending.id
    await repo.update_request(request)

    return RequestInput(
        interrupt_id=pending.id,
        message=pending.message,
        payload={
            "tipo": PendingKind.APPROVAL.value,
            "pendencia_id": pending.id,
            "gestor": {"nome": pending.manager_name, "email": pending.manager_email},
            "acessos_sensiveis": pending.sensitive_accesses,
        },
        response_schema=APPROVAL_SCHEMA,
    )


@node
async def provision_sensitive_node(request_id: str, admission_plan: dict, node_input: Any = None):
    """Sensitive branch: grant the sensitive accesses ONLY if the manager approved.

    `node_input` is the manager's answer after the pause, or None on the `skip`
    route (nothing sensitive). Anything other than `{"aprovado": true}` is a refusal:
    the request then ends without the sensitive accesses and without error.
    """
    plan = AdmissionPlan.model_validate(admission_plan)
    outcome = SensitiveOutcome()
    if node_input is None or not plan.sensitive():
        return Event(output=outcome)

    request = await repo.get_request(request_id)
    if not request:
        return Event(message=f"Request {request_id} not found.")  # type: ignore

    answer = node_input if isinstance(node_input, dict) else {}
    outcome.approved = answer.get("aprovado") is True

    pending = await repo.get_pending(request.current_pending_id) if request.current_pending_id else None
    if pending and pending.answered_at is None:
        pending.answer = answer
        pending.answered_at = datetime.now(timezone.utc)
        await repo.update_pending(pending)
    request.status = RequestStatus.PROCESSING
    request.current_pending_id = None
    await repo.update_request(request)
    await repo.add_audit_entry(
        request_id,
        "decisao_gestor",
        {
            "pendencia_id": pending.id if pending else None,
            "gestor": plan.manager.model_dump() if plan.manager else None,
            "aprovado": outcome.approved,
            "resposta": answer,
            "acessos_sensiveis": [{"sistema": a.system.value, "recurso": a.resource} for a in plan.sensitive()],
        },
    )
    if not outcome.approved:
        return Event(output=outcome)

    async def grant_system(system: System) -> list[operations.OperationResult]:
        return [
            await operations.grant(request_id, system, access.resource, plan.email, sensitive=True)
            for access in plan.for_system(system, sensitive=True)
        ]

    systems = list(dict.fromkeys(access.system for access in plan.sensitive()))
    for results in await asyncio.gather(*(grant_system(system) for system in systems)):
        outcome.operations.extend(results)
    return Event(output=outcome)


# --------------------------------------------------------------------------- #
# Termination: scope and parallel revocation                                   #
# --------------------------------------------------------------------------- #
@node
async def plan_termination_node(request_id: str, node_input: CheckedRequest):
    """Revocation scope: every GitHub team and chat channel of the policy, the
    e-mail account and every cloud assignment listed for the person (guarantee 5)."""
    scope = termination_scope()
    plan = TerminationPlan(
        person=node_input.person,
        email=node_input.email,
        github_teams=scope[System.GITHUB],
        chat_channels=scope[System.CHAT],
    )
    await repo.add_audit_entry(
        request_id,
        "plano_desligamento",
        {"email": plan.email, "escopo": {system.value: resources for system, resources in scope.items()}},
    )
    return Event(output=plan)


@node
async def revoke_email_node(request_id: str, node_input: TerminationPlan):
    """Parallel branch: delete the e-mail account."""
    return Event(output=await operations.revoke_email(request_id, node_input.email))


@node
async def revoke_github_node(request_id: str, node_input: TerminationPlan):
    """Parallel branch: leave every GitHub team of the policy."""
    return Event(output=await operations.revoke_github(request_id, node_input.email, node_input.github_teams))


@node
async def revoke_chat_node(request_id: str, node_input: TerminationPlan):
    """Parallel branch: leave every chat channel of the policy."""
    return Event(output=await operations.revoke_chat(request_id, node_input.email, node_input.chat_channels))


@node
async def revoke_cloud_node(request_id: str, node_input: TerminationPlan):
    """Parallel branch: remove every cloud role assignment of the person."""
    return Event(output=await operations.revoke_cloud(request_id, node_input.email))


# --------------------------------------------------------------------------- #
# End of the request                                                           #
# --------------------------------------------------------------------------- #
def _failures(join_output: Any) -> list[dict[str, Any]]:
    """Failed operations reported by the branches.

    After a resume in a new process the outputs of the branches that ran before
    the pause come back from the session as plain dicts, so both shapes are read.
    """
    failures: list[dict[str, Any]] = []
    for value in (join_output or {}).values():
        data = value.model_dump(mode="json") if isinstance(value, BaseModel) else value
        if isinstance(data, dict):
            failures.extend(op for op in data.get("operations", []) if isinstance(op, dict) and op.get("error"))
    return failures


@node
async def finish_request_node(request_id: str, node_input: Any):
    """Runs after the join of every branch: writes the outcome of the request.

    `falhou` only if some operation kept failing after every retry; the trail
    and the ledger say which one.
    """
    request = await repo.get_request(request_id)
    if not request:
        return Event(message=f"Request {request_id} not found.")  # type: ignore

    failures = _failures(node_input)
    summary = await operations.accesses_summary(request_id)
    request.current_pending_id = None
    if failures:
        request.status = RequestStatus.FAILED
        request.error = "; ".join(f"{op['system']} {op['action']} {op['resource']}: {op['error']}" for op in failures)
        await repo.update_request(request)
        await repo.add_audit_entry(request_id, "pedido_falhou", {"falhas": failures, "acessos": summary})
        return Event(message=f"Request {request_id} failed: {request.error}")  # type: ignore

    request.status = RequestStatus.COMPLETED
    request.error = None
    await repo.update_request(request)
    await repo.add_audit_entry(request_id, "pedido_concluido", {"acessos": summary})
    return Event(message=f"Request {request_id} completed.")  # type: ignore


@node
async def fail_request_node(request_id: str, node_input: Any):
    """The request cannot be applied (e.g. team or level missing from the policy)."""
    request = await repo.get_request(request_id)
    if not request:
        return Event(message=f"Request {request_id} not found.")  # type: ignore
    request.status = RequestStatus.FAILED
    request.current_pending_id = None
    request.error = str(node_input)
    await repo.update_request(request)
    await repo.add_audit_entry(request_id, "pedido_falhou", {"motivo": request.error})
    return Event(message=f"Request {request_id} failed: {request.error}")  # type: ignore
