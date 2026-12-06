"""Evaluator flow (README, steps 1-11) run against the API and the Nimbus systems.

Run it through `scripts/fluxo_avaliador.sh`, which executes this file inside the `api`
container in two parts and restarts the API between them (step 7):

    python scripts/fluxo_avaliador.py antes-do-reinicio   # steps 1-7, stops with Tiago pending
    python scripts/fluxo_avaliador.py depois-do-reinicio  # steps 7-11, after the restart

The first part saves what the second needs in `var/fluxo-avaliador.json`. Every check
looks at the API contract, the state of the simulated systems, the call registry, the
verifier exit code and the audit trail — never at the wording of the answers.
Exit code 0 means every check passed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from itertools import combinations
from pathlib import Path
from typing import Any

import httpx

API_URL = os.getenv("FLUXO_API_URL", "http://localhost:8000")
SYSTEMS_URL = os.getenv("NIMBUS_SYSTEMS_URL", "http://localhost:8100")
ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / "var" / "fluxo-avaliador.json"
DIRECTORY_LOG = ROOT / "var" / "diretorio-consultas.log"
REQUEST_TIMEOUT = httpx.Timeout(300.0, connect=10.0)

TEXTS = {
    "carla": "Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03.",
    "rodrigo": "Admissão do Rodrigo Salles como analista de produto pleno, começa semana que vem.",
    "beatriz": "Admissão da Beatriz Nunes, engenheira de software sênior no time de Plataforma, entra dia 01/04.",
    "tiago": "Admissão do Tiago Prado, engenheiro de software sênior no time de Plataforma.",
    "renata": "Admissão da Renata Duarte, analista de produto júnior no time de Pagamentos.",
    "marcos": "Desligamento do Marcos Vieira, último dia 30/04.",
    "priscila": "Desligamento da Priscila Alencar.",
}
CONTRACT_FIELDS = {"pedido_id", "situacao", "pendencia", "pedido", "acessos"}


class CheckFailed(Exception):
    """One evaluator check did not hold."""


# --------------------------------------------------------------------------- #
# Output and checks                                                            #
# --------------------------------------------------------------------------- #
failures: list[str] = []


def step(title: str) -> None:
    print(f"\n== {title}", flush=True)


def check(condition: bool, description: str, detail: Any = None) -> None:
    """Record one check; a failed check stops the flow (later steps depend on it)."""
    if condition:
        print(f"   ok    {description}", flush=True)
        return
    print(f"   FALHA {description}", flush=True)
    if detail is not None:
        print(f"         {json.dumps(detail, ensure_ascii=False, default=str)[:2000]}", flush=True)
    failures.append(description)
    raise CheckFailed(description)


# --------------------------------------------------------------------------- #
# HTTP helpers                                                                 #
# --------------------------------------------------------------------------- #
client = httpx.Client(timeout=REQUEST_TIMEOUT)


def api(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    response = client.request(method, f"{API_URL}{path}", json=body)
    try:
        payload = response.json()
    except ValueError:
        payload = response.text
    return response.status_code, payload


def systems(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    response = client.request(method, f"{SYSTEMS_URL}{path}", json=body)
    response.raise_for_status()
    return response.json() if response.content else None


def state_of(email: str) -> dict[str, Any]:
    return systems("GET", f"/admin/estado?email={email}")


def registry() -> list[dict[str, Any]]:
    return systems("GET", "/admin/registro")


def verifier(*args: str) -> int:
    """Run `nimbus-verificar` (the official checker) and return its exit code."""
    result = subprocess.run(["nimbus-verificar", *args], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"         verificador: {(result.stdout + result.stderr).strip()[:2000]}", flush=True)
    return result.returncode


def has_no_access(state: dict[str, Any]) -> bool:
    return not state["email"] and not state["times_github"] and not state["canais"] and not state["papeis_nuvem"]


# --------------------------------------------------------------------------- #
# Contract checks                                                              #
# --------------------------------------------------------------------------- #
def check_view(status: int, view: Any, expected_status: int, situacao: str, label: str) -> dict[str, Any]:
    check(status == expected_status, f"{label}: HTTP {expected_status}", {"status": status, "body": view})
    check(
        isinstance(view, dict) and set(view) == CONTRACT_FIELDS,
        f"{label}: objeto com os cinco campos do contrato",
        view,
    )
    check(view["situacao"] == situacao, f"{label}: situacao = {situacao}", view)
    if situacao == "concluido":
        check(view["pendencia"] is None, f"{label}: sem pendência", view)
    return view


def check_structured(view: dict[str, Any], label: str, **expected: str) -> None:
    pedido = view["pedido"]
    got = {key: pedido.get(key) for key in expected}
    check(got == expected, f"{label}: pedido estruturado {expected}", pedido)


def check_pending(view: dict[str, Any], kind: str, label: str) -> dict[str, Any]:
    pending = view["pendencia"]
    check(
        isinstance(pending, dict) and pending.get("tipo") == kind and pending.get("id") and pending.get("mensagem"),
        f"{label}: pendência do tipo {kind} com id e mensagem",
        pending,
    )
    return pending


def open_request(text: str) -> tuple[int, Any]:
    return api("POST", "/pedidos", {"texto": text})


def answer(request_id: str, pending_id: str, resposta: dict[str, Any]) -> tuple[int, Any]:
    return api("POST", f"/pedidos/{request_id}/respostas", {"pendencia_id": pending_id, "resposta": resposta})


# --------------------------------------------------------------------------- #
# Registry checks                                                              #
# --------------------------------------------------------------------------- #
def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value)


def overlapping_system_pairs(calls: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """Pairs of different systems with at least two calls whose intervals overlap."""
    pairs: set[tuple[str, str]] = set()
    for a, b in combinations(calls, 2):
        if a["sistema"] == b["sistema"]:
            continue
        if _instant(a["inicio"]) < _instant(b["fim"]) and _instant(b["inicio"]) < _instant(a["fim"]):
            pairs.add(tuple(sorted((a["sistema"], b["sistema"]))))
    return pairs


def check_no_duplicates(label: str) -> list[dict[str, Any]]:
    calls = registry()
    duplicated = [call for call in calls if call["efeito"] == "duplicado"]
    check(not duplicated, f"{label}: nenhuma chamada com efeito duplicado ({len(calls)} no registro)", duplicated)
    return calls


# --------------------------------------------------------------------------- #
# Part 1: steps 1-7 (until Tiago's approval is pending)                        #
# --------------------------------------------------------------------------- #
def before_restart() -> dict[str, Any]:
    saved: dict[str, Any] = {}

    step("1. reset e acessos iniciais do Marcos")
    systems("POST", "/admin/reset")
    systems("POST", "/admin/falhas", {s: {"modo": "nenhum"} for s in ("email", "github", "chat", "nuvem")})
    marcos = state_of("marcos.vieira@nimbus.dev")
    check(marcos["email"] and marcos["times_github"] and marcos["canais"] and marcos["papeis_nuvem"],
          "Marcos com os acessos iniciais", marcos)
    check(registry() == [], "registro vazio depois do reset")
    saved["directory_log_lines"] = len(DIRECTORY_LOG.read_text().splitlines()) if DIRECTORY_LOG.exists() else 0

    step("2. Carla conclui sem pendência, verificador 0, sistemas em paralelo")
    view = check_view(*open_request(TEXTS["carla"]), 201, "concluido", "Carla")
    check_structured(view, "Carla", tipo="admissao", pessoa="Carla Mendes", time="risco",
                     cargo="engenheiro-de-software", nivel="pleno")
    check(bool(view["acessos"]["criados"]), "Carla: acessos.criados preenchido", view["acessos"])
    check(verifier("--pessoa", "carla.mendes@nimbus.dev", "--time", "risco",
                   "--cargo", "engenheiro-de-software", "--nivel", "pleno") == 0, "Carla: verificador 0")
    carla_writes = [c for c in registry() if "carla.mendes@nimbus.dev" in json.dumps(c) and c["efeito"] != "nenhum"]
    pairs = overlapping_system_pairs(carla_writes)
    check(len({s for pair in pairs for s in pair}) == 4,
          f"Carla: os 4 sistemas com intervalos sobrepostos ({len(pairs)} pares de sistemas)", sorted(pairs))
    status, _ = api("GET", f"/pedidos/{view['pedido_id']}")
    check(status == 200, "Carla: GET /pedidos/{id} 200")

    step("3. Rodrigo sem time: dado_faltante e nada criado")
    view = check_view(*open_request(TEXTS["rodrigo"]), 201, "aguardando_resposta", "Rodrigo")
    first = check_pending(view, "dado_faltante", "Rodrigo")
    rodrigo_id = view["pedido_id"]
    check(has_no_access(state_of("rodrigo.salles@nimbus.dev")), "Rodrigo: nenhum acesso criado")

    step("4. Jurídico gera nova pergunta; Dados conclui")
    view = check_view(*answer(rodrigo_id, first["id"], {"texto": "É do time Jurídico"}), 200,
                      "aguardando_resposta", "Rodrigo/Jurídico")
    second = check_pending(view, "dado_faltante", "Rodrigo/Jurídico")
    check(second["id"] != first["id"], "Rodrigo/Jurídico: pendência nova (id novo)", [first["id"], second["id"]])
    check(has_no_access(state_of("rodrigo.salles@nimbus.dev")), "Rodrigo: ainda nenhum acesso criado")
    status, body = answer(rodrigo_id, first["id"], {"texto": "É do time de Dados"})
    check(status == 409, "Rodrigo: resposta à pendência antiga recebe 409", {"status": status, "body": body})
    view = check_view(*answer(rodrigo_id, second["id"], {"texto": "É do time de Dados"}), 200,
                      "concluido", "Rodrigo/Dados")
    check_structured(view, "Rodrigo", tipo="admissao", pessoa="Rodrigo Salles", time="dados",
                     cargo="analista-de-produto", nivel="pleno")
    check(verifier("--pessoa", "rodrigo.salles@nimbus.dev", "--time", "dados",
                   "--cargo", "analista-de-produto", "--nivel", "pleno") == 0, "Rodrigo: verificador 0")

    step("5. Beatriz aguarda a gestora com os não sensíveis criados")
    view = check_view(*open_request(TEXTS["beatriz"]), 201, "aguardando_resposta", "Beatriz")
    pending = check_pending(view, "aprovacao", "Beatriz")
    check("Sofia Arantes" in json.dumps(pending, ensure_ascii=False), "Beatriz: pendência identifica Sofia Arantes",
          pending)
    beatriz = state_of("beatriz.nunes@nimbus.dev")
    check("infraestrutura" not in beatriz["times_github"]
          and all(p["papel"] != "deploy-producao" for p in beatriz["papeis_nuvem"]),
          "Beatriz: infraestrutura e deploy-producao ainda ausentes", beatriz)
    check(verifier("--pessoa", "beatriz.nunes@nimbus.dev", "--time", "plataforma", "--cargo",
                   "engenheiro-de-software", "--nivel", "senior", "--sem-sensiveis") == 0,
          "Beatriz: não sensíveis já existem (verificador --sem-sensiveis 0)")

    step("6. gestora recusa: conclui sem os sensíveis")
    check_view(*answer(view["pedido_id"], pending["id"], {"aprovado": False}), 200, "concluido", "Beatriz/recusa")
    check(verifier("--pessoa", "beatriz.nunes@nimbus.dev", "--time", "plataforma", "--cargo",
                   "engenheiro-de-software", "--nivel", "senior", "--sem-sensiveis") == 0,
          "Beatriz: verificador --sem-sensiveis 0")

    step("7. Tiago aguarda aprovação (a API será reiniciada agora)")
    view = check_view(*open_request(TEXTS["tiago"]), 201, "aguardando_resposta", "Tiago")
    pending = check_pending(view, "aprovacao", "Tiago")
    saved["tiago"] = {"pedido_id": view["pedido_id"], "pendencia_id": pending["id"]}
    return saved


# --------------------------------------------------------------------------- #
# Part 2: steps 7-11 (after the API restart)                                   #
# --------------------------------------------------------------------------- #
def after_restart(saved: dict[str, Any]) -> None:
    tiago_id = saved["tiago"]["pedido_id"]
    tiago_pending = saved["tiago"]["pendencia_id"]

    step("7. depois do reinício: pendência mantida, aprovação cria os sensíveis, repetição 409")
    view = check_view(*api("GET", f"/pedidos/{tiago_id}"), 200, "aguardando_resposta", "Tiago após reinício")
    check(view["pendencia"]["id"] == tiago_pending, "Tiago: mesma pendência depois do reinício", view["pendencia"])
    check_view(*answer(tiago_id, tiago_pending, {"aprovado": True}), 200, "concluido", "Tiago/aprovação")
    check(verifier("--pessoa", "tiago.prado@nimbus.dev", "--time", "plataforma",
                   "--cargo", "engenheiro-de-software", "--nivel", "senior") == 0, "Tiago: verificador 0")
    before = (state_of("tiago.prado@nimbus.dev"), len(registry()), api("GET", f"/pedidos/{tiago_id}")[1])
    status, body = answer(tiago_id, tiago_pending, {"aprovado": True})
    check(status == 409, "Tiago: mesma resposta de novo recebe 409", {"status": status, "body": body})
    after = (state_of("tiago.prado@nimbus.dev"), len(registry()), api("GET", f"/pedidos/{tiago_id}")[1])
    check(before == after, "Tiago: nada mudou depois do 409 (estado, registro e pedido)", [before, after])

    step("8. chat indisponível 3x e nuvem grava-e-falha 1x: Renata conclui sem duplicado")
    systems("POST", "/admin/falhas", {"chat": {"modo": "indisponivel", "vezes": 3},
                                      "nuvem": {"modo": "grava_e_falha", "vezes": 1}})
    view = check_view(*open_request(TEXTS["renata"]), 201, "concluido", "Renata")
    check_structured(view, "Renata", tipo="admissao", pessoa="Renata Duarte", time="pagamentos",
                     cargo="analista-de-produto", nivel="junior")
    check(verifier("--pessoa", "renata.duarte@nimbus.dev", "--time", "pagamentos",
                   "--cargo", "analista-de-produto", "--nivel", "junior") == 0, "Renata: verificador 0")
    renata = state_of("renata.duarte@nimbus.dev")
    check(all(c["registros"] == 1 for c in renata["canais"]) and all(p["atribuicoes"] == 1 for p in renata["papeis_nuvem"]),
          "Renata: um registro por canal e uma atribuição por papel", renata)
    calls = check_no_duplicates("Renata")
    failed_writes = {c["sistema"] for c in calls if "renata.duarte" in json.dumps(c) and c["status"] in (503, 504)}
    check(failed_writes == {"chat", "nuvem"}, "Renata: as falhas ligadas aconteceram (chat 503, nuvem 504)",
          sorted(failed_writes))

    step("9. Marcos desligado sem sobra; Priscila intacta")
    systems("POST", "/admin/falhas", {"chat": {"modo": "nenhum"}, "nuvem": {"modo": "nenhum"}})
    priscila_before = state_of("priscila.alencar@nimbus.dev")
    check(not has_no_access(priscila_before), "Priscila: tem acessos antes do desligamento do Marcos", priscila_before)
    view = check_view(*open_request(TEXTS["marcos"]), 201, "concluido", "Marcos")
    check_structured(view, "Marcos", tipo="desligamento", pessoa="Marcos Vieira")
    check(bool(view["acessos"]["revogados"]), "Marcos: acessos.revogados preenchido", view["acessos"])
    check(verifier("--pessoa", "marcos.vieira@nimbus.dev", "--desligado") == 0, "Marcos: verificador --desligado 0")
    priscila_after = state_of("priscila.alencar@nimbus.dev")
    check(priscila_after == priscila_before, "Priscila: acessos intactos", [priscila_before, priscila_after])

    step("10. e-mail indisponível 2x: Priscila desligada sem sobra")
    systems("POST", "/admin/falhas", {"email": {"modo": "indisponivel", "vezes": 2}})
    check_view(*open_request(TEXTS["priscila"]), 201, "concluido", "Priscila")
    check(verifier("--pessoa", "priscila.alencar@nimbus.dev", "--desligado") == 0,
          "Priscila: verificador --desligado 0")
    calls = check_no_duplicates("fim do fluxo")
    email_503 = [c for c in calls if c["sistema"] == "email" and "priscila.alencar" in json.dumps(c) and c["status"] == 503]
    check(len(email_503) == 2, "Priscila: as 2 falhas do e-mail aconteceram", email_503)

    step("11. trilha do Tiago e log do diretório")
    status, trail = api("GET", f"/pedidos/{tiago_id}/trilha")
    check(status == 200 and isinstance(trail, list) and trail, "Tiago: trilha 200 e não vazia", trail)
    check(all(set(item) >= {"horario", "etapa", "detalhe"} for item in trail), "trilha: horario, etapa e detalhe")
    check([item["horario"] for item in trail] == sorted(item["horario"] for item in trail), "trilha em ordem")
    steps_seen = {item["etapa"] for item in trail}
    structured = [item["detalhe"] for item in trail if item["etapa"] in ("pedido_extraido", "pedido_conferido")]
    check(any(d.get("team") == "plataforma" and d.get("level") == "senior" for d in structured),
          "trilha: pedido estruturado (time e nível conferidos)", structured)
    decisions = [item["detalhe"] for item in trail if item["etapa"] == "decisao_gestor"]
    check(any(d.get("aprovado") is True for d in decisions), "trilha: decisão do gestor (aprovado)", decisions)
    calls = [item["detalhe"] for item in trail if item["etapa"] == "chamada_sistema"]
    check(calls and all(d.get("status") is not None or d.get("error") for d in calls)
          and {d["system"] for d in calls} == {"email", "github", "chat", "nuvem"},
          f"trilha: {len(calls)} chamadas aos 4 sistemas, cada uma com o resultado", sorted(steps_seen))
    trail_restart = [item for item in trail if item["etapa"] == "pausa"]
    check(bool(trail_restart), "trilha: registros de antes do reinício (pausa) continuam lá")
    lines = DIRECTORY_LOG.read_text().splitlines() if DIRECTORY_LOG.exists() else []
    new_lines = lines[saved["directory_log_lines"]:]
    tools = {line.split()[1] for line in new_lines if len(line.split()) > 1}
    check(bool(new_lines), f"var/diretorio-consultas.log: {len(new_lines)} consultas nesta rodada ({sorted(tools)})")


# --------------------------------------------------------------------------- #
# Entry point                                                                  #
# --------------------------------------------------------------------------- #
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("parte", choices=["antes-do-reinicio", "depois-do-reinicio"])
    args = parser.parse_args()
    try:
        if args.parte == "antes-do-reinicio":
            STATE_FILE.unlink(missing_ok=True)
            saved = before_restart()
            STATE_FILE.write_text(json.dumps(saved))
        else:
            check(STATE_FILE.exists(), f"{STATE_FILE.relative_to(ROOT)} da primeira parte existe")
            after_restart(json.loads(STATE_FILE.read_text()))
            STATE_FILE.unlink(missing_ok=True)
    except CheckFailed:
        print(f"\nFALHOU: {failures[-1]}", flush=True)
        return 1
    except httpx.HTTPError as exc:
        print(f"\nFALHOU: erro HTTP {exc!r}", flush=True)
        return 1
    print(f"\n{args.parte}: tudo certo", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
