"""Mapas de métricas CES por tipo de recurso.

Módulo **hoja**: no importa nada de `app`.

Vivían en `observability_service`, que re-exporta `obs_billing`/`obs_signals`,
que a su vez lo importan: el ciclo resolvía sólo si la cadena arrancaba por
`observability_service`.
"""
from __future__ import annotations

# Namespace + dim key por tipo de recurso (para discovery de métricas vía CES).
_TYPE_NAMESPACE: dict[str, str] = {
    "ecs": "SYS.ECS", "rds": "SYS.RDS", "elb": "SYS.ELB", "cce": "SYS.CCE",
}
_TYPE_DIM_KEY: dict[str, str] = {
    "ecs": "instance_id", "rds": "rds_cluster_id", "elb": "loadbalancer_id", "cce": "cluster_id",
}
