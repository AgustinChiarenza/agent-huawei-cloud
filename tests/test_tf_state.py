"""Tests para tf_state: síntesis de HCL desde state + schema del provider.

No depende de terraform real: arma state y schema dicts y verifica que
synthesize_resource_hcl produzca un bloque válido (required args presentes,
computed puros omitidos, bloques anidados y maps renderizados).
"""
from __future__ import annotations

from app import tf_state


def _schema() -> dict:
    """Schema minimal de huaweicloud_compute_instance (lo necesario para el test)."""
    return {
        "provider_schemas": {
            "registry.terraform.io/huaweicloud/huaweicloud": {
                "resource_schemas": {
                    "huaweicloud_compute_instance": {
                        "block": {
                            "attributes": {
                                "name": {"required": True},
                                "flavor_id": {"optional": True},
                                "image_id": {"optional": True, "computed": True},
                                "availability_zone": {"optional": True, "computed": True},
                                "access_ip_v4": {"computed": True},  # computed puro
                                "security_groups": {"optional": True},
                                "system_disk_size": {"optional": True},
                                "tags": {"optional": True, "computed": True},
                                "stop_before_destroy": {"optional": True},
                            },
                            "block_types": {
                                "network": {
                                    "min_items": 1, "max_items": 12,
                                    "block": {
                                        "attributes": {
                                            "uuid": {"optional": True, "computed": True},
                                            "port": {"optional": True, "computed": True},
                                            "fixed_ip_v4": {"optional": True, "computed": True},
                                            "mac": {"computed": True},  # computed puro
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
    }


def _state() -> dict:
    return {
        "version": 4, "resources": [{
            "type": "huaweicloud_compute_instance", "name": "Agents",
            "instances": [{
                "attributes": {
                    "id": "i-123",
                    "name": "agents-vm",
                    "flavor_id": "s6.large.2",
                    "image_id": "img-abc",
                    "availability_zone": "la-south-2a",
                    "access_ip_v4": "10.0.0.5",
                    "security_groups": ["default"],
                    "system_disk_size": 40,
                    "tags": {"env": "prod"},
                    "stop_before_destroy": False,
                    "network": [{"uuid": "net-abc", "port": "", "fixed_ip_v4": "10.0.0.5", "mac": "aa:bb"}],
                },
            }],
        }],
    }


def test_synthesize_includes_required_and_writeable():
    hcl = tf_state.synthesize_resource_hcl(
        "huaweicloud_compute_instance", "Agents", _state(), _schema()
    )
    assert hcl is not None
    # Required arg presente.
    assert 'name = "agents-vm"' in hcl
    # Optional+computed (writeable) presente.
    assert 'image_id = "img-abc"' in hcl
    assert 'availability_zone = "la-south-2a"' in hcl
    # Escalares y listas.
    assert 'security_groups = ["default"]' in hcl
    assert "system_disk_size = 40" in hcl
    assert "stop_before_destroy = false" in hcl


def test_synthesize_strips_computed_pure_and_id():
    hcl = tf_state.synthesize_resource_hcl(
        "huaweicloud_compute_instance", "Agents", _state(), _schema()
    )
    # id es read-only forzado (atributo standalone, no substring de flavor_id).
    assert "  id =" not in hcl
    # access_ip_v4 es computed puro (no optional).
    assert "access_ip_v4" not in hcl
    # mac es computed puro dentro del bloque network.
    assert "mac" not in hcl


def test_synthesize_renders_nested_block_and_map():
    hcl = tf_state.synthesize_resource_hcl(
        "huaweicloud_compute_instance", "Agents", _state(), _schema()
    )
    # Bloque network renderizado con sus attrs writeable.
    assert "network {" in hcl
    assert 'uuid = "net-abc"' in hcl
    assert 'fixed_ip_v4 = "10.0.0.5"' in hcl
    # Map attribute renderizado como HCL map.
    assert "tags = { env = \"prod\" }" in hcl


def test_synthesize_returns_none_if_not_in_state():
    state = {"resources": []}
    assert tf_state.synthesize_resource_hcl(
        "huaweicloud_compute_instance", "Agents", state, _schema()
    ) is None


def test_override_attribute_replaces_existing():
    hcl = 'resource "huaweicloud_compute_instance" "Agents" {\n  name = "x"\n  flavor_id = "s6.large.2"\n}\n'
    out = tf_state.override_attribute(hcl, "flavor_id", "s6.xlarge.4")
    assert 'flavor_id = "s6.xlarge.4"' in out
    assert 'flavor_id = "s6.large.2"' not in out
    # Otros attrs preservados.
    assert 'name = "x"' in out


def test_override_attribute_inserts_if_missing():
    hcl = 'resource "huaweicloud_compute_instance" "Agents" {\n  name = "x"\n}\n'
    out = tf_state.override_attribute(hcl, "flavor_id", "s6.large.2")
    assert 'flavor_id = "s6.large.2"' in out
    assert 'name = "x"' in out
