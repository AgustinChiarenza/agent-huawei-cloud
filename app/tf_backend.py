"""State backend OBS para Terraform.

Cuando `TF_STATE_BUCKET` está seteado, el pipeline usa un backend `obs` (S3-compatible)
para persistir el `terraform.tfstate` en Object Storage en vez del work dir efímero.
El bucket se auto-crea via SDK si `huaweicloudsdkobs` está instalado; si no, degrada
graceful (el usuario lo crea a mano).

Las AK/SK **no** van en el bloque backend: el backend OBS las lee de `AWS_ACCESS_KEY_ID`/
`AWS_SECRET_ACCESS_KEY` del env del subprocess (inyectadas por `run_terraform`).
"""
from __future__ import annotations

import logging
import os

from . import credentials

logger = logging.getLogger(__name__)

TF_STATE_BUCKET = os.getenv("TF_STATE_BUCKET", "").strip()
TF_STATE_REGION = os.getenv("TF_STATE_REGION", "").strip()
TF_STATE_PREFIX = os.getenv("TF_STATE_PREFIX", "iac").strip() or "iac"
TF_STATE_ENDPOINT = os.getenv("TF_STATE_ENDPOINT", "").strip()


def is_enabled() -> bool:
    """¿Hay backend OBS configurado?"""
    return bool(TF_STATE_BUCKET)


def _region() -> str:
    """Región del backend: explícita > creds > default."""
    if TF_STATE_REGION:
        return TF_STATE_REGION
    creds = credentials.resolve_creds()
    if creds is not None and creds.region:
        return creds.region
    return credentials.DEFAULT_REGION


def endpoint_for(region: str) -> str:
    """Endpoint OBS para una región: obs.<region>.myhuaweicloud.com."""
    return TF_STATE_ENDPOINT or f"obs.{region}.myhuaweicloud.com"


def state_key(conversation_id: int) -> str:
    """Key del state dentro del bucket: <prefix>/<conv_id>.tfstate."""
    return f"{TF_STATE_PREFIX}/{conversation_id}.tfstate"


def backend_block(conversation_id: int) -> str:
    """Bloque HCL `backend "obs" { ... }` para embeber en `terraform { }`.

    Sin access_key/secret_key: se leen de AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY
    del env del subprocess (S3-compatible).
    """
    region = _region()
    return (
        '  backend "obs" {\n'
        f'    bucket   = "{TF_STATE_BUCKET}"\n'
        f'    key      = "{state_key(conversation_id)}"\n'
        f'    region   = "{region}"\n'
        f'    endpoint = "{endpoint_for(region)}"\n'
        "  }\n"
    )


_bucket_ready = False


def ensure_state_bucket_once() -> dict:
    """`ensure_state_bucket` idempotente por proceso.

    Se llama desde el path del request (donde SÍ hay creds del usuario). Al
    arrancar el proceso ya no hay credenciales globales — a propósito —, así que
    el bucket no se puede asegurar en el startup.
    """
    global _bucket_ready
    if _bucket_ready:
        return {"ok": True, "bucket": TF_STATE_BUCKET, "created": False, "cached": True}
    result = ensure_state_bucket()
    if result.get("ok"):
        _bucket_ready = True
    return result


def ensure_state_bucket() -> dict:
    """Verifica/crea el bucket de state. Idempotente.

    Returns:
        {ok: bool, bucket, created, error?}
    """
    if not is_enabled():
        return {"ok": False, "error": "TF_STATE_BUCKET no configurado"}
    try:
        from huaweicloudsdkobs.v3.model.create_bucket_request import CreateBucketRequest  # type: ignore
        from huaweicloudsdkobs.v3.obs_client import ObsClient  # type: ignore
    except Exception as e:  # noqa: BLE001
        logger.warning("tf_backend: huaweicloudsdkobs no instalado (%s); creá el bucket %s a mano", e, TF_STATE_BUCKET)
        return {"ok": False, "error": f"huaweicloudsdkobs no instalado; creá el bucket '{TF_STATE_BUCKET}' a mano en OBS"}

    creds = credentials.resolve_creds()
    if creds is None:
        return {"ok": False, "error": "sin credenciales Huawei para crear el bucket"}

    region = _region()
    endpoint = endpoint_for(region)
    try:
        client = ObsClient(
            access_key_id=creds.access_key,
            secret_access_key=creds.secret_key,
            server=endpoint,
        )
        # HeadBucket — si existe, nada que hacer.
        try:
            head = client.headBucket(TF_STATE_BUCKET)
            if head is not None and getattr(head, "status", 200) < 400:
                return {"ok": True, "bucket": TF_STATE_BUCKET, "created": False}
        except Exception:  # noqa: BLE001
            pass  # no existe → lo creamos abajo

        # CreateBucket — private, estándar.
        req = CreateBucketRequest(bucket=TF_STATE_BUCKET, acl="private")
        resp = client.createBucket(req)
        status = getattr(resp, "status", 200) if resp is not None else 200
        if status < 400:
            logger.info("tf_backend: bucket %s creado en %s", TF_STATE_BUCKET, endpoint)
            return {"ok": True, "bucket": TF_STATE_BUCKET, "created": True}
        err = getattr(resp, "reason", "unknown") if resp is not None else "unknown"
        logger.warning("tf_backend: createBucket status=%s err=%s", status, err)
        return {"ok": False, "error": f"createBucket status={status}: {err}"}
    except Exception as e:  # noqa: BLE001
        logger.warning("tf_backend: ensure_state_bucket falló: %s", e)
        return {"ok": False, "error": str(e)}
