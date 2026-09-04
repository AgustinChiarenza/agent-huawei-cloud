# --- Builder: instala deps en venv -------------------------------------------
FROM python:3.11-slim AS builder

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends unzip curl ca-certificates \
    && curl -fsSL https://releases.hashicorp.com/terraform/1.9.8/terraform_1.9.8_linux_amd64.zip -o /tmp/terraform.zip \
    && unzip -o /tmp/terraform.zip -d /usr/local/bin/ \
    && rm /tmp/terraform.zip \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# --- Runtime: slim, non-root --------------------------------------------------
FROM python:3.11-slim AS runtime

WORKDIR /app

# Terraform binary + cert chain + healthcheck deps (curl) + openssl para el
# fallback self-signed del entrypoint cuando no se montan certs reales.
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates openssl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 1001 hwc \
    && useradd --system --uid 1001 --gid 1001 --home-dir /app --shell /usr/sbin/nologin hwc

COPY --from=builder /usr/local/bin/terraform /usr/local/bin/terraform
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY app/ app/
COPY frontend/ frontend/
COPY data/ data/
COPY migrations/ migrations/
COPY alembic.ini ./
COPY entrypoint.sh /app/entrypoint.sh

# data/ y /tmp/tls deben ser escribibles por el runtime user (BSS cache, uploads,
# work dirs de Terraform y certs self-signed efímeros cuando no se montan certs reales).
# tf_workdirs va montado como volumen nombrado: si no existe en la imagen como hwc,
# Docker crea el mountpoint como root y el proceso (USER hwc) no puede escribir →
# PermissionError en write_files → "Error interno en el stream."
RUN mkdir -p data/bss_cache data/tf_workdirs media /tmp/tls \
    && chown -R hwc:hwc /app /tmp/tls \
    && chmod +x /app/entrypoint.sh

USER hwc

EXPOSE 8000

# Healthcheck: /api/health es público (no requiere JWT). -k tolera self-signed.
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
    CMD curl -ksS --max-time 4 https://127.0.0.1:8000/api/health || exit 1

ENTRYPOINT ["/app/entrypoint.sh"]
