#!/usr/bin/env python3
"""
Probe de observabilidad contra una cuenta real de Huawei Cloud.

Valida el flujo completo (project_id → inventario → métricas) y lista los
nombres de métricas CES realmente disponibles para tus recursos, para confirmar
que los MetricSpec de app/observability_service.py coinciden con tu cuenta.

Uso (no hardcodea nada, lee de env):
  export OBS_AK="tu-access-key"
  export OBS_SK="tu-secret-key"
  export OBS_REGION="la-south-2"
  python scripts/obs_probe.py
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import credentials
from app import observability_service as obs
from app.obs_client import ObsError


def main():
    ak = os.environ.get("OBS_AK")
    sk = os.environ.get("OBS_SK")
    region = os.environ.get("OBS_REGION", "la-south-2")
    if not ak or not sk:
        print("Faltan OBS_AK / OBS_SK en el entorno."); sys.exit(1)

    credentials.set_credentials(ak, sk, region)

    print(f"\n== Cuenta ({region}) ==")
    try:
        s = obs.account_summary()
        print(f"  project_id: {s.get('project_id')}")
    except ObsError as e:
        print(f"  ERROR: {e}"); sys.exit(1)

    print("\n== Inventario ==")
    resources = obs.list_resources()
    print(f"  {len(resources)} recursos")
    for r in resources[:10]:
        print(f"   - {r['type']:4} {r['name']:20} {r['status']:10} {r.get('ip') or r.get('engine') or r.get('cidr') or ''}")

    # Lista métricas CES reales para el primer ECS (validación de nombres).
    ecs = next((r for r in resources if r["type"] == "ecs"), None)
    if ecs:
        print(f"\n== Métricas CES disponibles para ECS {ecs['name']} ==")
        try:
            from huaweicloudsdkces.v1 import ListMetricsRequest
            from app import obs_client
            req = ListMetricsRequest(namespace="SYS.ECS", dim_0=f"instance_id,{ecs['id']}")
            resp = obs_client.client("ces").list_metrics(req)
            for mi in getattr(resp, "metrics", None) or []:
                print(f"   - {mi.metric_name}")
        except Exception as e:
            print(f"   (no se pudo listar métricas: {e})")

        print("\n== Trae cpu_util (nuestro MetricSpec) ==")
        m = obs.get_metric("SYS.ECS", "cpu_util", "instance_id", ecs["id"], window_min=15)
        print(f"   puntos: {len(m['points'])}  unit: {m['unit']}  "
              f"último: {m['points'][-1]['avg'] if m['points'] else 'sin datos'}")
    else:
        print("\n  No hay ECS para validar métricas.")

    print("\n== Overview ==")
    o = obs.overview(window_min=15)
    print(f"  total={o['total']} by_type={o['by_type']} by_status={o['by_status']}")


if __name__ == "__main__":
    main()
