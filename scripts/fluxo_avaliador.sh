#!/usr/bin/env bash
# Evaluator flow (README, steps 1-11) against the stack from `docker compose up`.
#
#   scripts/fluxo_avaliador.sh        # one run
#   scripts/fluxo_avaliador.sh 3      # three runs in a row
#
# Each run executes scripts/fluxo_avaliador.py inside the `api` container (the same
# network namespace as the Nimbus services, so the verifier and the systems are on
# localhost), restarts the API while Tiago's approval is pending (step 7) and goes on.
# Exits with 1 on the first failed check.
set -euo pipefail
cd "$(dirname "$0")/.."

runs="${1:-1}"

wait_api() {
  for _ in $(seq 1 60); do
    code=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/pedidos/ping || true)
    [ "$code" = "404" ] && return 0
    sleep 1
  done
  echo "API não respondeu em http://localhost:8000" >&2
  return 1
}

for run in $(seq 1 "$runs"); do
  echo "################ rodada $run de $runs ################"
  wait_api
  started=$(date +%s)
  docker compose exec -T api python scripts/fluxo_avaliador.py antes-do-reinicio

  echo
  echo "== 7. reiniciando a API (docker compose restart api)"
  docker compose restart api
  wait_api

  docker compose exec -T api python scripts/fluxo_avaliador.py depois-do-reinicio
  echo "rodada $run: OK em $(( $(date +%s) - started )) s"
done
