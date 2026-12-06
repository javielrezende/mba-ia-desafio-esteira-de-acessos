"""Terminal driver of the access pipeline workflow (no API).

Runs the workflow with sessions in the database, so each command can be a new
process (as after an API restart):

    python main.py abrir "Admissão da Carla Mendes, engenheira de software plena no time de Risco."
    python main.py responder PED-XXXX PEN-XXXX '{"texto": "É do time de Dados"}'
    python main.py ver PED-XXXX

In Docker: `docker compose exec api python main.py ...`.
"""

import argparse
import asyncio
import json
import logging
from typing import Any

import env  # noqa: F401  (loads .env before anything reads the environment)
from google.adk import Runner
from google.adk.sessions import DatabaseSessionService
from google.genai import types

from agents.access_pipeline.agent import app
from agents.access_pipeline.nodes import HR_ANSWERS_KEY, REQUEST_ID_KEY
from agents.access_pipeline.operations import accesses_summary
from db import repo
from db.engine import SESSION_DB_URL, close_db, init_db
from db.models import PendingKind, RequestModel, RequestStatus

logger = logging.getLogger(__name__)

USER_ID = "rh"
REQUEST_INPUT = "adk_request_input"

session_service = DatabaseSessionService(db_url=SESSION_DB_URL)
runner = Runner(app=app, session_service=session_service)


async def _run(session_id: str, content: types.Content) -> None:
    """Run until the request finishes or pauses for a human.

    An exception that escapes the workflow (e.g. the model or the directory is
    unreachable) marks the request `falhou` and goes to the trail.
    """
    try:
        async for _ in runner.run_async(user_id=USER_ID, session_id=session_id, new_message=content):
            pass
    except Exception as error:
        logger.exception("workflow of request %s failed", session_id)
        request = await repo.get_request(session_id)
        if request:
            request.status = RequestStatus.FAILED
            request.current_pending_id = None
            request.error = f"{error.__class__.__name__}: {error}"
            await repo.update_request(request)
            await repo.add_audit_entry(session_id, "pedido_falhou", {"motivo": request.error})


def _pending_view(pending) -> dict[str, Any] | None:
    if pending is None:
        return None
    view: dict[str, Any] = {"id": pending.id, "tipo": pending.kind.value, "mensagem": pending.message}
    if pending.kind == PendingKind.APPROVAL:
        view["gestor"] = {"nome": pending.manager_name, "email": pending.manager_email}
        view["acessos_sensiveis"] = pending.sensitive_accesses or []
    return view


async def _view(request_id: str) -> dict[str, Any]:
    request = await repo.get_request(request_id)
    if not request:
        return {"erro": f"pedido {request_id} não existe"}
    pending = await repo.get_pending(request.current_pending_id) if request.current_pending_id else None
    structured = request.structured
    return {
        "pedido_id": request.id,
        "situacao": request.status.value,
        "pendencia": _pending_view(pending),
        "pedido": {
            "tipo": structured.kind.value if structured.kind else None,
            "pessoa": structured.person,
            "time": structured.team,
            "cargo": structured.role,
            "nivel": structured.level,
        },
        "acessos": await accesses_summary(request_id),
        "email": request.person_email,
        "erro": request.error,
        "trilha": [
            {"horario": entry.at.isoformat(), "etapa": entry.step, "detalhe": entry.detail}
            for entry in await repo.list_audit_entries(request_id)
        ],
    }


async def open_request(text: str) -> dict[str, Any]:
    request = await repo.create_request(RequestModel(text=text))
    await repo.add_audit_entry(request.id, "pedido_recebido", {"texto": text})
    await session_service.create_session(
        app_name=runner.app_name,
        user_id=USER_ID,
        session_id=request.id,
        state={REQUEST_ID_KEY: request.id, HR_ANSWERS_KEY: []},
    )
    await _run(request.id, types.Content(role="user", parts=[types.Part.from_text(text="process")]))
    return await _view(request.id)


async def answer(request_id: str, pending_id: str, response: dict[str, Any]) -> dict[str, Any]:
    request = await repo.get_request(request_id)
    if not request:
        return {"erro": f"pedido {request_id} não existe"}
    if request.current_pending_id != pending_id:
        return {"erro": f"409: não existe pendência {pending_id} nesse pedido"}
    resume = types.Content(
        role="user",
        parts=[types.Part(function_response=types.FunctionResponse(id=pending_id, name=REQUEST_INPUT, response=response))],
    )
    await _run(request_id, resume)
    return await _view(request_id)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("abrir").add_argument("texto")
    reply = sub.add_parser("responder")
    reply.add_argument("pedido_id")
    reply.add_argument("pendencia_id")
    reply.add_argument("resposta", help='JSON, e.g. \'{"texto": "..."}\'')
    sub.add_parser("ver").add_argument("pedido_id")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING)
    await init_db()
    try:
        if args.command == "abrir":
            result = await open_request(args.texto)
        elif args.command == "responder":
            result = await answer(args.pedido_id, args.pendencia_id, json.loads(args.resposta))
        else:
            result = await _view(args.pedido_id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())
