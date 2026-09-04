#!/bin/sh
# Entrypoint: garantiza TLS certs y levanta uvicorn.
#
# Prioridad para los certificados:
#   1. $TLS_CERT_FILE / $TLS_KEY_FILE (paths absolutos, p. ej. montados como secret)
#   2. /app/cert.pem / /app/key.pem (montados como volumen)
#   3. Genera self-signed efímero en /tmp/tls/ (sólo para review/dev — NO usar en prod
#      sin montar certs reales; el self-signed cambia en cada arranque).
#
# El default sigue siendo HTTPS (como antes), así no rompe clientes que ya hablaban
# https://eip.  Para servir HTTP plano, set TLS_ENABLED=0.
set -eu

CERT_FILE="${TLS_CERT_FILE:-/app/cert.pem}"
KEY_FILE="${TLS_KEY_FILE:-/app/key.pem}"

if [ "${TLS_ENABLED:-1}" = "0" ]; then
    exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
fi

have_cert=1
[ -f "$CERT_FILE" ] || have_cert=0
[ -f "$KEY_FILE" ]  || have_cert=0

if [ "$have_cert" = "0" ]; then
    echo "[entrypoint] No hay TLS certs montados; genero self-signed efímero en /tmp/tls." >&2
    mkdir -p /tmp/tls
    CERT_FILE=/tmp/tls/cert.pem
    KEY_FILE=/tmp/tls/key.pem
    openssl req -x509 -newkey rsa:2048 -nodes \
        -keyout "$KEY_FILE" -out "$CERT_FILE" \
        -days 365 -subj "/CN=huawei-iac-studio" >/dev/null 2>&1 || {
        echo "[entrypoint] openssl falló — arranco sin TLS (HTTP plano)." >&2
        exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
    }
fi

exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" \
    --ssl-keyfile "$KEY_FILE" --ssl-certfile "$CERT_FILE"
