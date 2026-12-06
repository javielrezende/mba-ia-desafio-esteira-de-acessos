"""Deterministic nodes of the access pipeline.

The extractor agent only reads the HR text. Everything else is code: the
directory check (through the MCP server), the questions to HR, the e-mail
address and the access list (from `dados/politica.json`).
"""

import logging
from datetime import datetime, timezone
from typing import Any

from google.adk import Context, Event
from google.adk.events import EventActions, RequestInput
from google.adk.workflow import node
from pydantic import BaseModel, Field, ValidationError

from agents.access_pipeline.agents.request_extractor.agent import (
    CatalogRole,
    HrAnswer,
    RequestExtractorInput,
    RequestExtractorOutput,
)
from db import repo
from db.models import PendingKind, PendingModel, RequestKind, RequestModel, RequestStatus, StructuredRequest
from mcp_clients import directory_mcp
from policy.access_policy import compute_admission_accesses, termination_scope
from policy.email_address import build_email

logger = logging.getLogger(__name__)

# State keys (seeded by the driver/API when the session is created, or by the nodes).
REQUEST_ID_KEY = "request_id"
HR_ANSWERS_KEY = "hr_answers"

# Response expected for a question to HR (contract: {"texto": "..."}).
HR_ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"texto": {"type": "string"}},
    "required": ["texto"],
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


@node
async def plan_admission_node(request_id: str, node_input: CheckedRequest):
    """Accesses of the new person, computed by the policy (no side effects yet)."""
    accesses = compute_admission_accesses(node_input.team or "", node_input.level or "", node_input.email)
    await repo.add_audit_entry(
        request_id,
        "plano_admissao",
        {
            "email": node_input.email,
            "gestor": node_input.manager.model_dump() if node_input.manager else None,
            "acessos": [access.as_dict() for access in accesses],
        },
    )
    return Event(message=f"Admission of {node_input.person} planned: {len(accesses)} accesses.")  # type: ignore


@node
async def plan_termination_node(request_id: str, node_input: CheckedRequest):
    """Revocation scope of the person (no side effects yet)."""
    scope = termination_scope()
    await repo.add_audit_entry(
        request_id,
        "plano_desligamento",
        {"email": node_input.email, "escopo": {system.value: resources for system, resources in scope.items()}},
    )
    return Event(message=f"Termination of {node_input.person} planned.")  # type: ignore
