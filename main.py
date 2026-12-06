"""Terminal driver of the access pipeline (same functions as the API, no HTTP).

Each command can be a new process (as after an API restart):

    python main.py abrir "Admissão da Carla Mendes, engenheira de software plena no time de Risco."
    python main.py responder PED-XXXX PEN-XXXX '{"texto": "É do time de Dados"}'
    python main.py ver PED-XXXX
    python main.py trilha PED-XXXX

In Docker: `docker compose exec api python main.py ...`.
"""

import argparse
import asyncio
import json
import logging

from fastapi import HTTPException

import web
from db.engine import close_db, init_db


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("abrir").add_argument("texto")
    reply = sub.add_parser("responder")
    reply.add_argument("pedido_id")
    reply.add_argument("pendencia_id")
    reply.add_argument("resposta", help='JSON, e.g. \'{"texto": "..."}\'')
    sub.add_parser("ver").add_argument("pedido_id")
    sub.add_parser("trilha").add_argument("pedido_id")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING)
    await init_db()
    try:
        if args.command == "abrir":
            result = await web.request_view(await web.open_request(args.texto))
        elif args.command == "responder":
            request = await web.answer_pending(args.pedido_id, args.pendencia_id, json.loads(args.resposta))
            result = await web.request_view(request)
        elif args.command == "ver":
            result = await web.get_request(args.pedido_id)
        else:
            result = await web.get_trail(args.pedido_id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except HTTPException as error:
        print(json.dumps({"status": error.status_code, "erro": error.detail}, ensure_ascii=False, indent=2))
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())
