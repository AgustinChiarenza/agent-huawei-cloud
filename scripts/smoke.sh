#!/usr/bin/env bash
# Smoke del stack completo contra una base LIMPIA.
#
# Es el único chequeo que valida la promesa de "llave en mano": el bug de
# `BOOLEAN DEFAULT 1` en la migración baseline sólo aparecía con un volumen
# nuevo — con una base ya migrada, el baseline no vuelve a correr y no se ve.
#
# Uso: ./scripts/smoke.sh [--keep]   (--keep no baja el stack al terminar)
set -euo pipefail

cd "$(dirname "$0")/.."
KEEP="${1:-}"

limpiar() {
  [ "$KEEP" = "--keep" ] && { echo "[smoke] stack en pie (--keep)"; return; }
  docker compose down -v >/dev/null 2>&1 || true
}
trap limpiar EXIT

# hwc-ops-mcp se buildea desde MCP/mcp-huawei-cloud, que es un submodule. En un
# clone sin --recurse-submodules el directorio está vacío y compose falla con un
# "failed to read dockerfile" que no dice nada.
if [ ! -f MCP/mcp-huawei-cloud/hwc-ops-bss/Dockerfile ]; then
  echo "[smoke] inicializando submodule MCP/mcp-huawei-cloud"
  git submodule update --init --recursive MCP/mcp-huawei-cloud
fi

echo "[smoke] volumen limpio"
docker compose down -v >/dev/null 2>&1 || true

echo "[smoke] build + up"
docker compose up -d --build >/dev/null

echo "[smoke] esperando a que la app esté healthy"
for i in $(seq 1 60); do
  estado=$(docker compose ps --format '{{.Service}} {{.Status}}' | awk '$1=="app"{print $0}')
  case "$estado" in
    *healthy*) echo "[smoke] app healthy"; break ;;
  esac
  [ "$i" = "60" ] && { echo "[smoke] FALLA: la app nunca quedó healthy"; docker compose logs app | tail -40; exit 1; }
  sleep 3
done

fallo=0
verificar() {
  local nombre="$1" cmd="$2" esperado="$3"
  local got; got=$(eval "$cmd" 2>/dev/null || true)
  if [[ "$got" == *"$esperado"* ]]; then
    echo "[smoke]   ok    $nombre"
  else
    echo "[smoke]   FALLA $nombre — esperaba '$esperado', recibió '${got:0:120}'"
    fallo=1
  fi
}

verificar "health"            "curl -sk https://localhost/api/health"                  '"status":"ok"'
verificar "migraciones"       "curl -sk https://localhost/api/health"                  '"db":"ok"'
verificar "front servido"     "curl -sk -o /dev/null -w '%{http_code}' https://localhost/"  "200"
verificar "exporter cerrado"  "curl -sk -o /dev/null -w '%{http_code}' https://localhost/api/obs/prometheus" "401"
verificar "grafana cerrado"   "curl -sk -o /dev/null -w '%{http_code}' https://localhost/grafana/"           "401"

# Los MCP son opcionales: si no levantaron, se avisa pero no rompe el smoke.
for svc in terraform-mcp hwc-ops-mcp; do
  if docker compose ps --format '{{.Service}}' | grep -q "^${svc}$"; then
    echo "[smoke]   ok    $svc arriba"
  else
    echo "[smoke]   nota  $svc no está corriendo (opcional)"
  fi
done

[ "$fallo" = "0" ] && echo "[smoke] OK" || { echo "[smoke] con fallas"; exit 1; }
