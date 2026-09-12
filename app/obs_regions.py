"""
Regiones de Huawei Cloud: nombres legibles y a cuáles mirar.

Dos cosas que suenan parecido y no lo son:

- **Traducir**: BSS Intl devuelve `region_name` en chino. `translate_region` lo
  pasa a una etiqueta legible, priorizando el nombre chino (es lo que BSS dice
  que es la región) y cayendo al código.
- **Elegir**: `regiones_a_mirar` decide sobre qué regiones se arma el inventario.
  Antes era siempre una (la del login) y un cliente con infra en tres regiones
  veía un tercio de la suya, con los costos y los detectores calculados sobre esa
  parte — sin ninguna señal de que faltaba algo.
"""
from __future__ import annotations

import os

from . import obs_client
from .obs_client import require_creds

# --- Región: BSS Intl devuelve region_name en chino → traducir a ES ----------
# Mapa de nombres chinos (formato BSS: "<zona>-<ciudad><n>") → etiqueta ES.
# Prioridad: el nombre chino es autoritativo (BSS dice qué región es).
_REGION_ZH_TO_ES: dict[str, str] = {
    # China
    "中国-香港": "Hong Kong",
    "华北-北京一": "Beijing 1", "华北-北京二": "Beijing 2", "华北-北京四": "Beijing 4",
    "华北-乌兰察布": "Ulanqab", "华北-乌兰察布一": "Ulanqab",
    "华东-上海一": "Shanghai 1", "华东-上海二": "Shanghai 2",
    "华南-广州": "Guangzhou", "华南-广州一": "Guangzhou",
    "西南-贵阳一": "Guiyang 1",
    # Latinoamérica
    "拉美-圣地亚哥": "Santiago",
    "拉美-圣保罗一": "São Paulo", "拉美-圣保罗二": "São Paulo 2",
    "拉美-布宜诺斯艾利斯一": "Buenos Aires", "拉美-布宜诺斯艾利斯二": "Buenos Aires 2",
    "拉美-利马一": "Lima",
    "拉美-墨西哥城一": "Mexico City", "拉美-墨西哥城二": "Mexico City 2",
    # APAC
    "亚太-新加坡一": "Singapore", "亚太-新加坡二": "Singapore 2",
    "亚太-雅加达一": "Jakarta", "亚太-吉隆坡一": "Kuala Lumpur",
    "亚太-曼谷一": "Bangkok", "亚太-孟买一": "Mumbai",
    "亚太-东京一": "Tokyo", "亚太-首尔一": "Seoul",
    # EMEA
    "欧洲-都柏林一": "Dublin", "欧洲-法兰克福一": "Frankfurt",
    "欧洲-阿姆斯特丹一": "Amsterdam",
    "非洲-约翰内斯堡一": "Johannesburg", "中东-迪拜一": "Dubai",
    "俄罗斯-莫斯科一": "Moscow",
}
# Códigos de región → español (más estables que el nombre chino). Son los
# códigos del registro del SDK: `la-south-2` es Santiago (no São Paulo, que es
# `sa-brazil-1`), y los que parecen de AWS (`sa-east-1`, `eu-west-1`…) no
# existen en Huawei Cloud.
_REGION_CODE_TO_ES: dict[str, str] = {
    "la-south-2": "Santiago", "sa-brazil-1": "São Paulo",
    "na-mexico-1": "Mexico City", "la-north-2": "Mexico City 2",
    "ap-southeast-1": "Hong Kong", "ap-southeast-2": "Bangkok",
    "ap-southeast-3": "Singapore", "ap-southeast-4": "Jakarta",
    "my-kualalumpur-1": "Kuala Lumpur",
    "cn-east-3": "Shanghai 1", "cn-east-2": "Shanghai 2",
    "cn-north-4": "Beijing 4", "cn-north-1": "Beijing 1", "cn-north-2": "Beijing 2",
    "cn-south-1": "Guangzhou", "cn-southwest-2": "Guiyang 1", "cn-north-9": "Ulanqab",
    "eu-west-101": "Dublin", "eu-west-0": "Paris", "tr-west-1": "Istanbul",
    "af-south-1": "Johannesburg", "af-north-1": "Cairo",
    "me-east-1": "Riyadh", "ae-ad-1": "Abu Dhabi", "ru-moscow-1": "Moscow",
}


def translate_region(name: str | None, code: str | None = None) -> str | None:
    """Traduce region_name (chino, autoritativo de BSS) o region code a ES.
    Prioriza el nombre chino (es lo que BSS dice que es la región)."""
    if not name and not code:
        return None
    if name and name in _REGION_ZH_TO_ES:
        return _REGION_ZH_TO_ES[name]
    if code and code in _REGION_CODE_TO_ES:
        return _REGION_CODE_TO_ES[code]
    return name or code


# El fan-out es paralelo, así que mirar N regiones tarda lo que la más lenta, no
# N veces. Aun así hay tope: cada región son 8 listers y una cuenta puede tener
# proyecto habilitado en muchas donde no hay nada.
MULTI_REGION = os.getenv("HUAWEI_MULTI_REGION", "1") == "1"
MAX_REGIONES = int(os.getenv("HUAWEI_MAX_REGIONES", "6"))


def regiones_a_mirar(regiones: list[str] | None) -> list[str]:
    """Qué regiones se consultan: explícitas > env > descubiertas > la del login."""
    creds = require_creds()
    if regiones:
        return regiones[:MAX_REGIONES]

    fijas = [r.strip() for r in os.getenv("HUAWEI_REGIONS", "").split(",") if r.strip()]
    if fijas:
        return fijas[:MAX_REGIONES]

    if not MULTI_REGION:
        return [creds.region]

    return obs_client.regiones_de_la_cuenta()[:MAX_REGIONES]
