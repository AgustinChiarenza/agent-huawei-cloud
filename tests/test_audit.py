"""Línea de tiempo de auditoría.

Los datos ya existían repartidos en tres tablas; lo que faltaba era leerlos
juntos y en orden. Es lo que responde "quién autorizó este cambio en producción
y qué se ejecutó" — la primera pregunta de cualquier revisión de compliance.
"""
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_iac_test_audit.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest
from fastapi.testclient import TestClient

from app import audit
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import AgentRun, ProposedAction, User


@pytest.fixture(autouse=True)
def fresh_db():
    from app import rate_limit
    rate_limit.reset()
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        db.add(User(id=1, email="ana@example.com", password_hash="x"))
        db.add(User(id=2, email="otro@example.com", password_hash="x"))
        db.commit()
    yield
    Base.metadata.drop_all(bind=engine)


def _accion(user_id=1, kind="tf_apply", status="applied", target_id="7", **kw):
    ahora = datetime.now(UTC).replace(tzinfo=None)
    return ProposedAction(
        user_id=user_id, kind=kind, target_type="conversation", target_id=target_id,
        target_name=f"conversación {target_id}", reason="pedido en modo plan",
        params_json=json.dumps({
            "cambios": {"crea": 3, "destruye": 1},
            "costo": {"monthly_delta": 42.5},
            "guardrails": {"allowed": True, "violations": []},
        }),
        result_json=json.dumps({"ok": True}) if status == "applied" else None,
        status=status, created_at=ahora, resolved_at=ahora, **kw,
    )


def _run(user_id=1, **kw):
    ahora = datetime.now(UTC).replace(tzinfo=None)
    return AgentRun(
        user_id=user_id, conversation_id=7, goal="cuánto gasté?", status="done",
        steps_json=json.dumps([{"tool": "bss_total_cost", "ok": True, "ms": 1800}]),
        tokens=1200, created_at=ahora, finished_at=ahora, **kw,
    )


def test_muestra_quien_aprobo_que_y_cuando():
    with SessionLocal() as db:
        db.add(_accion()); db.commit()
        eventos = audit.timeline(db, 1)

    assert len(eventos) == 1
    e = eventos[0]
    assert e["quien"] == "ana@example.com"
    assert e["verbo"] == "aplicó"
    assert e["que"] == "tf_apply"
    assert e["ts"]


def test_trae_lo_que_una_auditoria_necesita_saber():
    """Qué se iba a tocar y cuánto costaba, no sólo que pasó algo."""
    with SessionLocal() as db:
        db.add(_accion()); db.commit()
        e = audit.timeline(db, 1)[0]

    assert e["crea"] == 3
    assert e["destruye"] == 1
    assert e["costo_mensual"] == 42.5
    assert e["guardrails"]["allowed"] is True
    assert e["resultado_ok"] is True


def test_distingue_aprobado_de_rechazado():
    with SessionLocal() as db:
        db.add(_accion(status="rejected", target_id="8")); db.commit()
        e = audit.timeline(db, 1)[0]
    assert e["verbo"] == "rechazó"
    assert e["estado"] == "rejected"


def test_mezcla_consultas_y_cambios_en_orden():
    with SessionLocal() as db:
        db.add(_run()); db.add(_accion()); db.commit()
        eventos = audit.timeline(db, 1)

    tipos = {e["tipo"] for e in eventos}
    assert tipos == {"accion", "consulta"}
    ts = [e["ts"] for e in eventos]
    assert ts == sorted(ts, reverse=True), "del más reciente al más viejo"


def test_solo_cambios_deja_afuera_las_consultas():
    """En una auditoría, las consultas son ruido."""
    with SessionLocal() as db:
        db.add(_run()); db.add(_accion()); db.commit()
        eventos = audit.timeline(db, 1, solo_cambios=True)

    assert [e["tipo"] for e in eventos] == ["accion"]


def test_no_muestra_lo_de_otro_usuario():
    with SessionLocal() as db:
        db.add(_accion(user_id=2, target_id="99")); db.add(_accion(user_id=1)); db.commit()
        eventos = audit.timeline(db, 1)

    assert len(eventos) == 1
    assert eventos[0]["quien"] == "ana@example.com"


def test_respeta_la_ventana_de_dias():
    viejo = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=90)
    with SessionLocal() as db:
        a = _accion(); a.created_at = viejo; a.resolved_at = viejo
        db.add(a); db.commit()
        assert audit.timeline(db, 1, dias=30) == []
        assert len(audit.timeline(db, 1, dias=120)) == 1


def test_el_resumen_cuenta_lo_que_importa():
    with SessionLocal() as db:
        db.add(_accion(status="applied"))
        db.add(_accion(status="rejected", target_id="8"))
        db.add(_accion(status="pending", target_id="9"))
        db.add(_run())
        db.commit()
        r = audit.resumen(audit.timeline(db, 1))

    assert r["cambios_aplicados"] == 1
    assert r["cambios_rechazados"] == 1
    assert r["pendientes_de_aprobacion"] == 1
    assert r["consultas"] == 1


def test_el_endpoint_requiere_sesion():
    with TestClient(app) as c:
        assert c.get("/api/audit/timeline").status_code == 401


def test_el_endpoint_devuelve_timeline_y_resumen():
    with TestClient(app) as c:
        tok = c.post("/api/users/register",
                     json={"email": "aud@example.com", "password": "password123"}
                     ).json()["access_token"]
        uid = c.get("/api/users/me", headers={"Authorization": f"Bearer {tok}"}).json()["id"]
        with SessionLocal() as db:
            db.add(_accion(user_id=uid)); db.commit()

        r = c.get("/api/audit/timeline", headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 200
        d = r.json()
        assert d["resumen"]["cambios_aplicados"] == 1
        assert d["eventos"][0]["verbo"] == "aplicó"
