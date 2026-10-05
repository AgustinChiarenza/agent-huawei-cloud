"""Leer las métricas de pods de Prometheus tiene tres trampas que cuestan plata.

1. **Doble conteo por contenedor.** cAdvisor expone una serie por contenedor y
   además roll-ups del cgroup padre (`container=""`). Sin filtrar
   `container!=""` el uso de cada pod se cuenta dos veces y el costo sale al
   doble.

2. **Las horas no salen de un promedio.** Un gauge ausente no vale 0: no tiene
   muestra. Así que `avg_over_time` no dice cuánto tiempo vivió un pod — un pod
   que vivió 3 h de un día daría el mismo promedio que uno que vivió 24. Hay
   que contar puntos con un `query_range` de step conocido.

3. **Memoria en bytes.** kube-state-metrics y cAdvisor dan bytes; el costo se
   calcula en GB. Un factor 2^30 de error no se nota en un número lindo, se
   nota en la factura.
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from app import pod_metrics
from app.pod_metrics import PodMetricsError

GB = 1024.0 ** 3


class _Respuesta:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload) if isinstance(payload, dict) else str(payload)

    def json(self):
        if isinstance(self._payload, dict):
            return self._payload
        raise ValueError("no es JSON")


def _vector(series):
    return {"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": m, "value": [0, str(v)]} for m, v in series]}}


def _matriz(series):
    return {"status": "success", "data": {"resultType": "matrix", "result": [
        {"metric": m, "values": [[0, "1"]] * puntos} for m, puntos in series]}}


class _Prometheus:
    """Fake que responde según el PromQL que le llega. Registra las consultas."""

    def __init__(self, **respuestas):
        self.respuestas = respuestas
        self.consultas: list[str] = []
        self.params: list[dict] = []

    def __call__(self, url, params=None, headers=None, timeout=None):
        q = (params or {}).get("query", "")
        self.consultas.append(q)
        self.params.append(dict(params or {}))
        if "kube_pod_info" in q and "start" in (params or {}):
            return _Respuesta(self.respuestas.get("horas_pod", _matriz([])))
        if "kube_node_info" in q and "start" in (params or {}):
            return _Respuesta(self.respuestas.get("horas_nodo", _matriz([])))
        if "kube_pod_info" in q:
            return _Respuesta(self.respuestas.get("pod_nodo", _vector([])))
        if 'resource="cpu"' in q and "kube_pod_container" in q:
            return _Respuesta(self.respuestas.get("cpu_req", _vector([])))
        if 'resource="memory"' in q and "kube_pod_container" in q:
            return _Respuesta(self.respuestas.get("ram_req", _vector([])))
        if "container_cpu_usage_seconds_total" in q:
            return _Respuesta(self.respuestas.get("cpu_uso", _vector([])))
        if "container_memory_working_set_bytes" in q:
            return _Respuesta(self.respuestas.get("ram_uso", _vector([])))
        if "kube_node_status_capacity" in q and 'resource="cpu"' in q:
            return _Respuesta(self.respuestas.get("cap_cpu", _vector([])))
        if "kube_node_status_capacity" in q:
            return _Respuesta(self.respuestas.get("cap_ram", _vector([])))
        if "kube_node_labels" in q:
            return _Respuesta(self.respuestas.get("flavores", _vector([])))
        return _Respuesta(_vector([]))


@pytest.fixture(autouse=True)
def con_url(monkeypatch):
    monkeypatch.setenv("POD_METRICS_PROM_URL", "http://prom:9090")
    monkeypatch.delenv("POD_METRICS_PROM_TOKEN", raising=False)
    yield


def test_sin_url_configurada_explica_que_falta(monkeypatch):
    monkeypatch.delenv("POD_METRICS_PROM_URL", raising=False)
    monkeypatch.delenv("PROMETHEUS_URL", raising=False)
    with pytest.raises(PodMetricsError, match="POD_METRICS_PROM_URL"):
        pod_metrics.prometheus_url()


def test_acepta_prometheus_url_como_alias(monkeypatch):
    monkeypatch.delenv("POD_METRICS_PROM_URL", raising=False)
    monkeypatch.setenv("PROMETHEUS_URL", "http://otro:9090/")
    assert pod_metrics.prometheus_url() == "http://otro:9090"


def test_suma_los_contenedores_del_mismo_pod_y_pasa_bytes_a_gb(monkeypatch):
    prom = _Prometheus(
        pod_nodo=_vector([({"namespace": "ns", "pod": "p1", "node": "n1"}, 1)]),
        cpu_req=_vector([({"namespace": "ns", "pod": "p1"}, 0.75)]),
        ram_req=_vector([({"namespace": "ns", "pod": "p1"}, 2 * GB)]),
        cpu_uso=_vector([({"namespace": "ns", "pod": "p1"}, 0.25)]),
        ram_uso=_vector([({"namespace": "ns", "pod": "p1"}, 1.5 * GB)]),
    )
    monkeypatch.setattr(pod_metrics.httpx, "get", prom)
    muestras, _ = pod_metrics.muestras(1.0)
    assert len(muestras) == 1
    m = muestras[0]
    assert m.cpu_request == pytest.approx(0.75)
    assert m.ram_request_gb == pytest.approx(2.0)
    assert m.ram_usage_gb == pytest.approx(1.5)
    assert m.node == "n1"


def test_el_promql_filtra_el_cgroup_padre(monkeypatch):
    """Sin `container!=""` el uso del pod se cuenta doble (roll-up de cAdvisor)."""
    prom = _Prometheus()
    monkeypatch.setattr(pod_metrics.httpx, "get", prom)
    pod_metrics.muestras(1.0)
    uso = [q for q in prom.consultas if "container_cpu_usage_seconds_total" in q]
    mem = [q for q in prom.consultas if "container_memory_working_set_bytes" in q]
    assert uso and all('container!=""' in q for q in uso)
    assert mem and all('container!=""' in q for q in mem)


def test_las_horas_salen_de_contar_puntos_no_del_promedio(monkeypatch):
    """Ventana de 10 h, step de 60 s: 300 puntos son 5 h de vida, no 10."""
    prom = _Prometheus(
        pod_nodo=_vector([({"namespace": "ns", "pod": "corto", "node": "n1"}, 1)]),
        horas_pod=_matriz([({"pod": "corto"}, 300)]),
    )
    monkeypatch.setattr(pod_metrics.httpx, "get", prom)
    muestras, _ = pod_metrics.muestras(10.0)
    assert muestras[0].horas == pytest.approx(5.0, abs=0.05)


def test_las_horas_nunca_pasan_la_ventana(monkeypatch):
    prom = _Prometheus(
        pod_nodo=_vector([({"namespace": "ns", "pod": "p", "node": "n1"}, 1)]),
        horas_pod=_matriz([({"pod": "p"}, 99999)]),
    )
    monkeypatch.setattr(pod_metrics.httpx, "get", prom)
    muestras, _ = pod_metrics.muestras(2.0)
    assert muestras[0].horas == pytest.approx(2.0)


def test_el_step_crece_con_la_ventana(monkeypatch):
    """Con step chico y ventana larga Prometheus rechaza el rango."""
    assert pod_metrics._paso(1.0) == 60
    paso_mes = pod_metrics._paso(24 * 30)
    assert paso_mes > 60
    assert 24 * 30 * 3600 / paso_mes <= pod_metrics._MAX_PUNTOS


def test_el_nodo_trae_capacidad_flavor_y_horas(monkeypatch):
    prom = _Prometheus(
        cap_cpu=_vector([({"node": "n1"}, 4)]),
        cap_ram=_vector([({"node": "n1"}, 8 * GB)]),
        flavores=_vector([({"node": "n1",
                            "label_node_kubernetes_io_instance_type": "x0.4u.8g"}, 1)]),
        horas_nodo=_matriz([({"node": "n1"}, 60)]),
    )
    monkeypatch.setattr(pod_metrics.httpx, "get", prom)
    _, nodos = pod_metrics.muestras(2.0)
    assert nodos["n1"]["vcpus"] == 4
    assert nodos["n1"]["ram_gb"] == pytest.approx(8.0)
    assert nodos["n1"]["flavor"] == "x0.4u.8g"
    assert nodos["n1"]["hours"] == pytest.approx(1.0, abs=0.05)


def test_un_nodo_sin_label_de_instance_type_queda_sin_flavor(monkeypatch):
    """No se inventa: quien orqueste lo resuelve por CCE."""
    prom = _Prometheus(cap_cpu=_vector([({"node": "n1"}, 4)]))
    monkeypatch.setattr(pod_metrics.httpx, "get", prom)
    _, nodos = pod_metrics.muestras(1.0)
    assert nodos["n1"]["flavor"] is None


def test_un_pod_sin_nodo_no_entra(monkeypatch):
    """Sin nodo no hay precio: mejor que no aparezca que un costo inventado."""
    prom = _Prometheus(
        pod_nodo=_vector([({"namespace": "ns", "pod": "p1"}, 1)]),
        cpu_req=_vector([({"namespace": "ns", "pod": "p1"}, 1.0)]),
    )
    monkeypatch.setattr(pod_metrics.httpx, "get", prom)
    muestras, _ = pod_metrics.muestras(1.0)
    assert muestras == []


def test_un_prometheus_que_contesta_mal_se_reporta(monkeypatch):
    monkeypatch.setattr(pod_metrics.httpx, "get",
                        lambda *a, **k: _Respuesta({"detail": "nope"}, status_code=503))
    with pytest.raises(PodMetricsError, match="503"):
        pod_metrics.muestras(1.0)


def test_una_consulta_rechazada_se_reporta(monkeypatch):
    monkeypatch.setattr(pod_metrics.httpx, "get", lambda *a, **k: _Respuesta(
        {"status": "error", "error": "parse error"}))
    with pytest.raises(PodMetricsError, match="parse error"):
        pod_metrics.muestras(1.0)


def test_prometheus_caido_no_tira_un_error_de_httpx(monkeypatch):
    import httpx

    def explota(*a, **k):
        raise httpx.ConnectError("sin ruta al host")

    monkeypatch.setattr(pod_metrics.httpx, "get", explota)
    with pytest.raises(PodMetricsError, match="no responde"):
        pod_metrics.muestras(1.0)


def test_manda_el_token_si_esta(monkeypatch):
    """AOM y los Prometheus detrás de proxy lo piden."""
    monkeypatch.setenv("POD_METRICS_PROM_TOKEN", "tok")
    assert pod_metrics._headers() == {"Authorization": "Bearer tok"}
    monkeypatch.delenv("POD_METRICS_PROM_TOKEN")
    assert pod_metrics._headers() == {}


def test_una_ventana_no_positiva_se_rechaza():
    with pytest.raises(ValueError):
        pod_metrics.muestras(0)


def test_la_ventana_se_formatea_para_promql():
    assert pod_metrics._ventana(24) == "24h"
    assert pod_metrics._ventana(1.5) == "90m"
    assert pod_metrics._ventana(0.25) == "15m"
