"""
Tests unitarios de la capa de observabilidad. Sin red: mockean los clientes
SDK vía monkeypatch sobre `obs_client.client` y `obs_client.project_id.
"""
import time

import pytest

from app import observability_service as obs
from app import obs_client


# --- Fakes mínimos ---------------------------------------------------------

class _FakeResp:
    def __init__(self, **kw): self.__dict__.update(kw)


class _FakeServer:
    def __init__(self, id, name, status):
        self.id, self.name, self.status = id, name, status
        self.flavor = type("F", (), {"id": "c7.xlarge"})()
        self.addresses = {"vpc": [{"version": 4, "addr": "10.0.0.%s" % id[-1]}]}


class _FakeCESClient:
    # Métricas descubiertas por namespace (simula list_metrics de CES).
    _BY_NS = {
        "SYS.ECS": ["cpu_util", "mem_usedPercent", "disk_util_inband",
                    "disk_read_bytes_rate", "disk_write_bytes_rate",
                    "net_bitRate_in", "net_bitRate_out",
                    "net_packetRate_in", "net_packetRate_out"],
        "SYS.RDS": ["cpu_util", "mem_util", "disk_util", "rds_connection_count",
                    "rds_inband_traffic_in", "rds_inband_traffic_out", "rds_iops"],
        "SYS.ELB": ["l7_http_2xx", "l7_http_3xx", "l7_http_4xx", "l7_http_5xx",
                    "m1_cps", "m1_concurrent_connection", "m1_net_in", "m1_net_out"],
        "SYS.CCE": ["cpu_usage_rate", "mem_usage_rate"],
    }

    def list_metrics(self, req):
        names = self._BY_NS.get(req.namespace, [])
        metrics = []
        for n in names:
            mi = type("M", (), {})()
            mi.namespace, mi.metric_name = req.namespace, n
            mi.dimensions = []
            metrics.append(mi)
        meta = type("X", (), {"next_marker": None})()
        return _FakeResp(metrics=metrics, meta_data=meta)

    def show_metric_data(self, req):
        # Devuelve 3 datapoints con average creciente.
        dp = type("D", (), {})()
        dp.average, dp.max, dp.min = 42.0, 80.0, 10.0
        dp.timestamp = int(time.time() * 1000)
        dp.unit = "%"
        return _FakeResp(datapoints=[dp, dp, dp], metric_name=req.metric_name)


class _FakeECSClient:
    def list_servers_details(self, req):
        return _FakeResp(servers=[_FakeServer("id-1", "web-1", "ACTIVE"),
                                  _FakeServer("id-2", "web-2", "STOPPED")])


class _FakeEmptyClient:
    def list_instances(self, req):
        i = type("I", (), {})()
        i.id, i.name, i.status = "rds-1", "db-1", "ACTIVE"
        i.datastore = type("D", (), {"type": "PostgreSQL"})()
        i.flavor_ref = "rds.pg.xlarge"
        return _FakeResp(instances=[i])

    def list_load_balancers(self, req):
        lb = type("LB", (), {})()
        lb.id, lb.name = "lb-1", "elb-1"
        lb.provisioning_status, lb.operating_status = "ACTIVE", "ONLINE"
        lb.vip_address = "10.0.0.9"
        return _FakeResp(loadbalancers=[lb])

    def list_vpcs(self, req):
        v = type("V", (), {})()
        v.id, v.name, v.status, v.cidr = "vpc-1", "vpc-1", "ACTIVE", "10.0.0.0/16"
        return _FakeResp(vpcs=[v])


@pytest.fixture
def mock_sdk(monkeypatch):
    """Reemplaza project_id y el factory de clientes por fakes."""
    monkeypatch.setattr(obs_client, "project_id", lambda region: "proj-fake")
    def fake_client(service):
        if service == "ecs": return _FakeECSClient()
        if service == "ces": return _FakeCESClient()
        return _FakeEmptyClient()
    monkeypatch.setattr(obs_client, "client", fake_client)
    # El módulo de servicio importa obs_client directamente.
    monkeypatch.setattr(obs.obs_client, "client", fake_client)
    monkeypatch.setattr(obs.obs_client, "project_id", lambda region: "proj-fake")


# --- Tests -----------------------------------------------------------------

def test_metric_specs_known_types():
    assert len(obs.metric_specs("ecs")) == 9
    assert obs.metric_specs("rds")[0].label == "CPU"
    assert obs.metric_specs("unknown") == ()


def test_cce_metric_specs():
    specs = obs.metric_specs("cce")
    assert [s.metric_name for s in specs] == ["cpu_usage_rate", "mem_usage_rate"]
    assert specs[0].namespace == "SYS.CCE"
    assert specs[0].dim_key == "cluster_id"


def test_account_summary(mock_sdk):
    s = obs.account_summary()
    assert s["configured"] is True
    assert s["region"] == "la-south-2"
    assert s["project_id"] == "proj-fake"


def test_list_resources_normalizes_ecs(mock_sdk):
    items = obs.list_resources(["ecs"])
    assert len(items) == 2
    r = items[0]
    assert r["type"] == "ecs" and r["region"] == "la-south-2"
    assert r["status"] == "ACTIVE"
    assert r["ip"].startswith("10.0.0.")


def test_list_resources_all_types(mock_sdk):
    items = obs.list_resources()
    types = {r["type"] for r in items}
    assert types == {"ecs", "rds", "elb", "vpc"}


def test_get_metric_shape(mock_sdk):
    m = obs.get_metric("SYS.ECS", "cpu_util", "instance_id", "id-1", window_min=5)
    assert m["namespace"] == "SYS.ECS"
    assert m["metric_name"] == "cpu_util"
    assert len(m["points"]) == 3
    assert m["points"][0]["avg"] == 42.0
    assert m["unit"] == "%"


def test_resource_metrics_for_ecs(mock_sdk):
    metrics = obs.resource_metrics("ecs", "id-1", window_min=5)
    labels = [m["label"] for m in metrics]
    assert labels == ["CPU", "Memoria", "Disco", "Disco lectura", "Disco escritura",
                      "Red entrada", "Red salida", "Paquetes in", "Paquetes out"]
    assert all("points" in m for m in metrics)


def test_resource_metrics_unknown_type(mock_sdk):
    assert obs.resource_metrics("vpc", "id-1") == []


def test_overview_aggregates(mock_sdk):
    o = obs.overview(window_min=5)
    assert o["total"] == 5  # 2 ECS + 1 RDS + 1 ELB + 1 VPC
    assert o["by_type"]["ecs"] == 2
    assert o["by_type"]["rds"] == 1
    assert o["by_status"]["ACTIVE"] == 4
    assert o["by_status"]["STOPPED"] == 1
    assert len(o["top_cpu"]) == 2
    assert o["top_cpu"][0]["cpu_avg"] == 42.0


def test_obs_error_when_no_login():
    from app import credentials
    credentials.clear()
    with pytest.raises(obs_client.ObsError):
        obs_client.require_creds()


# --- RMS (toda la cuenta) --------------------------------------------------

class _FakeResourceEntity:
    def __init__(self, id, name, provider, type, tags=None):
        self.id, self.name, self.provider, self.type = id, name, provider, type
        self.region_id = "la-south-2"
        self.provisioning_state = "ACTIVE"
        self.tags = tags or {}


class _FakePageInfo:
    def __init__(self, next_marker=None): self.next_marker = next_marker


class _FakeRmsClient:
    def __init__(self, resources): self._resources = resources
    def list_all_resources(self, req):
        return _FakeResp(resources=self._resources, page_info=_FakePageInfo(None))
    def list_all_tags(self, req):
        t = type("T", (), {})()
        t.key, t.values = "env", ["prod", "staging"]
        return _FakeResp(tags=[t], page_info=_FakePageInfo(None))


@pytest.fixture
def mock_rms(monkeypatch):
    monkeypatch.setattr(obs_client, "project_id", lambda region: "proj-fake")
    rms = _FakeRmsClient([
        _FakeResourceEntity("ecs-1", "web-1", "ecs", "instances", {"env": "prod"}),
        _FakeResourceEntity("obs-1", "bucket-1", "obs", "buckets", {"env": "staging"}),
    ])
    def fake_client(service):
        if service == "rms": return rms
        return _FakeRmsClient([])
    monkeypatch.setattr(obs_client, "client", fake_client)
    monkeypatch.setattr(obs.obs_client, "client", fake_client)
    return rms


def test_list_all_resources_normalizes_with_tags(mock_rms):
    items = obs.list_all_resources()
    assert len(items) == 2
    r = items[0]
    assert r["source"] == "rms"
    assert r["provider"] == "ecs"
    assert r["type"] == "ecs"  # friendly = provider
    assert r["kind"] == "instances"  # tipo crudo de RMS
    assert r["metric_type"] == "ecs"  # tiene métricas CES
    assert items[1]["metric_type"] is None  # obs no tiene métricas
    assert r["tags"] == {"env": "prod"}
    assert r["region"] == "la-south-2"
    assert r["status"] == "ACTIVE"


def test_list_all_tags(mock_rms):
    tags = obs.list_all_tags()
    assert tags[0]["key"] == "env"
    assert tags[0]["values"] == ["prod", "staging"]


def test_resource_metrics_for_cce(mock_sdk):
    metrics = obs.resource_metrics("cce", "cluster-1", window_min=5)
    assert [m["label"] for m in metrics] == ["CPU", "Memoria"]
    assert all("points" in m for m in metrics)
