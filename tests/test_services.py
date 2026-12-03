import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine
from sqlmodel.pool import StaticPool

import api_gateway.main as gw_main
import device_registry.main as dr_main
import incident_analytics.main as ia_main
import shared.db as shared_db
import telemetry_service.main as ts_main


def log_resp(label: str, resp, info: str | None = None):
    if info is None:
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail")
                if isinstance(detail, list):
                    info = detail[0].get("msg", "ошибка валидации")
                else:
                    info = str(detail)
            except Exception:
                info = "ошибка"
        elif resp.status_code == 204:
            info = "удалено (пустой ответ)"
        else:
            info = "успешно"
    print(f"\n  [{resp.status_code}] {label}: {info}", end=" ", flush=True)
    return resp


@pytest.fixture()
def env(monkeypatch):
    """Изолированная in-memory БД и 3 тестовых клиента для каждого теста."""
    test_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(test_engine, "connect")
    def enable_sqlite_fk(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    SQLModel.metadata.create_all(test_engine)

    def get_test_session():
        with Session(test_engine) as session:
            yield session

    dr_main.app.dependency_overrides[shared_db.get_session] = get_test_session
    ts_main.app.dependency_overrides[shared_db.get_session] = get_test_session
    ia_main.app.dependency_overrides[shared_db.get_session] = get_test_session

    dr_client = TestClient(dr_main.app)
    ts_client = TestClient(ts_main.app)
    ia_client = TestClient(ia_main.app)

    def fake_get(url, timeout=3.0):
        if "/validators/" in url:
            v_id = url.rsplit("/validators/", 1)[-1]
            return dr_client.get(f"/validators/{v_id}")
        raise AssertionError(f"Unexpected GET URL: {url}")

    def fake_post(url, json, timeout=3.0):
        if url.endswith("/incidents"):
            return ia_client.post("/incidents", json=json)
        raise AssertionError(f"Unexpected POST URL: {url}")

    monkeypatch.setattr(ts_main.httpx, "get", fake_get)
    monkeypatch.setattr(ts_main.httpx, "post", fake_post)
    monkeypatch.setattr(ia_main, "print", lambda *a, **kw: None, raising=False)

    yield {"dr": dr_client, "ts": ts_client, "ia": ia_client}

    dr_main.app.dependency_overrides.clear()
    ts_main.app.dependency_overrides.clear()
    ia_main.app.dependency_overrides.clear()


@pytest.fixture()
def dr(env):
    return env["dr"]


@pytest.fixture()
def ts(env):
    return env["ts"]


@pytest.fixture()
def ia(env):
    return env["ia"]


@pytest.fixture()
def active_vehicle(dr):
    resp = dr.post("/vehicles", json={
        "bort_number": "А100ВС77",
        "route_number": "М15",
        "model": "ЛиАЗ-5292",
        "is_active": True,
    })
    assert resp.status_code == 201
    return resp.json()


@pytest.fixture()
def depot_vehicle(dr):
    resp = dr.post("/vehicles", json={
        "bort_number": "Х999ХХ77",
        "route_number": "900",
        "model": "НефАЗ-5299",
        "is_active": False,
    })
    assert resp.status_code == 201
    return resp.json()


@pytest.fixture()
def stock_validator(dr):
    resp = dr.post("/validators", json={
        "serial_number": "SN-100",
        "model": "Validator Pro X2",
        "mac_address": "AA:BB:CC:11:22:33",
        "manufacture_date": "2026-01-10",
    })
    assert resp.status_code == 201
    return resp.json()


@pytest.fixture()
def online_validator(dr, active_vehicle, stock_validator):
    resp = dr.put(
        f"/validators/{stock_validator['id']}/vehicle",
        json={"vehicle_id": active_vehicle["id"]},
    )
    assert resp.status_code == 200
    return resp.json()


# ==============================================================================
# 1. КОНТЕКСТ 1: ТРАНСПОРТНЫЕ СРЕДСТВА (/vehicles)
# ==============================================================================

class TestVehicles:
    def test_create_201(self, dr):
        resp = dr.post("/vehicles", json={
            "bort_number": "К404РТ77",
            "route_number": "М2",
            "model": "ЛиАЗ-5292.65",
            "is_active": True,
        })
        log_resp("Создание ТС", resp, f"борт {resp.json().get('bort_number')} (id={resp.json().get('id')})")
        assert resp.status_code == 201

    def test_duplicate_409(self, dr, active_vehicle):
        resp = log_resp("Дубликат ТС", dr.post("/vehicles", json={
            "bort_number": active_vehicle["bort_number"],
            "route_number": "М15",
            "model": "ЛиАЗ-5292",
        }))
        assert resp.status_code == 409

    def test_validation_422(self, dr):
        resp = log_resp("Валидация VehicleCreate", dr.post("/vehicles", json={
            "bort_number": "А",
            "route_number": "М2",
            "model": "ЛиАЗ",
        }))
        assert resp.status_code == 422

    def test_update_200(self, dr, active_vehicle):
        resp = dr.patch(f"/vehicles/{active_vehicle['id']}", json={"route_number": "Т88", "is_active": False})
        log_resp("Обновление ТС", resp, f"новый маршрут {resp.json().get('route_number')}")
        assert resp.status_code == 200

    def test_delete_204(self, dr, active_vehicle, online_validator):
        resp = log_resp("Удаление ТС", dr.delete(f"/vehicles/{active_vehicle['id']}"))
        assert resp.status_code == 204
        assert dr.get(f"/validators/{online_validator['id']}").json()["status"] == "На складе"


# ==============================================================================
# 2. КОНТЕКСТ 1: ВАЛИДАТОРЫ (/validators)
# ==============================================================================

class TestValidators:
    def test_create_201(self, dr):
        resp = dr.post("/validators", json={
            "serial_number": "VAL-2026-0010",
            "model": "Validator Pro X2",
            "mac_address": "AA:BB:CC:11:22:10",
            "manufacture_date": "2026-03-01",
        })
        log_resp("Регистрация валидатора", resp, f"статус '{resp.json().get('status')}'")
        assert resp.status_code == 201

    def test_duplicate_409(self, dr, stock_validator):
        resp = log_resp("Дубликат валидатора", dr.post("/validators", json={
            "serial_number": stock_validator["serial_number"],
            "model": "Validator Pro X2",
            "mac_address": "AA:BB:CC:99:99:99",
            "manufacture_date": "2026-03-01",
        }))
        assert resp.status_code == 409

    def test_validation_422(self, dr):
        resp = log_resp("Валидация ValidatorCreate", dr.post("/validators", json={
            "serial_number": "SN-VALID-1",
            "model": "Validator Pro X2",
            "mac_address": "SHORT",
            "manufacture_date": "not-a-date",
        }))
        assert resp.status_code == 422

    def test_bind_active_200(self, dr, active_vehicle, stock_validator):
        resp = dr.put(
            f"/validators/{stock_validator['id']}/vehicle",
            json={"vehicle_id": active_vehicle["id"]},
        )
        log_resp("Привязка к активному ТС", resp, f"статус '{resp.json().get('status')}'")
        assert resp.status_code == 200

    def test_bind_depot_400(self, dr, depot_vehicle, stock_validator):
        resp = log_resp("Привязка к ТС в депо", dr.put(
            f"/validators/{stock_validator['id']}/vehicle",
            json={"vehicle_id": depot_vehicle["id"]},
        ))
        assert resp.status_code == 400

    def test_dismount_200(self, dr, online_validator):
        resp = dr.delete(f"/validators/{online_validator['id']}/vehicle", params={"reason": "Поломка кулера"})
        log_resp("Снятие валидатора с ТС", resp, f"статус '{resp.json().get('status')}'")
        assert resp.status_code == 200

    def test_return_to_stock_200(self, dr, online_validator):
        dr.delete(f"/validators/{online_validator['id']}/vehicle", params={"reason": "Тест"})
        resp = dr.patch(
            f"/validators/{online_validator['id']}",
            json={"firmware_version": "2.2.0", "status": "На складе"},
        )
        log_resp("Возврат из ремонта", resp, f"статус '{resp.json().get('status')}', прошивка 2.2.0")
        assert resp.status_code == 200

    def test_delete_online_400(self, dr, online_validator):
        resp = log_resp("Удаление валидатора на линии", dr.delete(f"/validators/{online_validator['id']}"))
        assert resp.status_code == 400

    def test_delete_stock_204(self, dr, stock_validator):
        resp = log_resp("Удаление валидатора со склада", dr.delete(f"/validators/{stock_validator['id']}"))
        assert resp.status_code == 204


# ==============================================================================
# 3. КОНТЕКСТ 2: ТЕЛЕМЕТРИЯ (/telemetry)
# ==============================================================================

class TestTelemetry:
    def test_normal_201(self, ts, stock_validator):
        resp = ts.post("/telemetry", json={
            "validator_id": stock_validator["id"],
            "temperature": 50.0,
            "voltage": 13.2,
            "nfc_is_working": True,
        })
        log_resp("Нормальная телеметрия", resp, f"incident_triggered={resp.json().get('incident_triggered')}")
        assert resp.status_code == 201
        assert resp.json()["incident_triggered"] is False

    def test_overheat_incident_201(self, ts, stock_validator):
        resp = ts.post("/telemetry", json={
            "validator_id": stock_validator["id"],
            "temperature": 88.5,
            "voltage": 13.0,
            "nfc_is_working": True,
        })
        log_resp("Перегрев 88.5°C", resp, f"создан инцидент #{resp.json().get('incident_id')}")
        assert resp.status_code == 201
        assert resp.json()["incident_triggered"] is True

    def test_duplicate_fault_201(self, ts, stock_validator):
        ts.post("/telemetry", json={
            "validator_id": stock_validator["id"],
            "temperature": 88.0,
            "voltage": 13.0,
            "nfc_is_working": True,
        })
        resp = ts.post("/telemetry", json={
            "validator_id": stock_validator["id"],
            "temperature": 91.0,
            "voltage": 13.0,
            "nfc_is_working": True,
        })
        log_resp("Повторный перегрев (дедупликация)", resp, f"incident_triggered={resp.json().get('incident_triggered')}")
        assert resp.status_code == 201
        assert resp.json()["incident_triggered"] is False

    def test_unknown_validator_404(self, ts):
        resp = log_resp("Телеметрия неизвестного валидатора", ts.post("/telemetry", json={
            "validator_id": 9999,
            "temperature": 45.0,
            "voltage": 12.5,
            "nfc_is_working": True,
        }))
        assert resp.status_code == 404

    def test_validation_422(self, ts, stock_validator):
        resp = log_resp("Валидация TelemetryCreate", ts.post("/telemetry", json={
            "validator_id": stock_validator["id"],
            "temperature": 250.0,
            "voltage": -5.0,
            "nfc_is_working": True,
        }))
        assert resp.status_code == 422

    def test_online_status_200(self, ts, stock_validator):
        ts.post("/telemetry", json={
            "validator_id": stock_validator["id"],
            "temperature": 45.0,
            "voltage": 13.0,
            "nfc_is_working": True,
        })
        resp = ts.get(f"/telemetry/status/{stock_validator['id']}")
        log_resp("Онлайн-статус валидатора", resp, f"status='{resp.json().get('status')}'")
        assert resp.status_code == 200
        assert resp.json()["status"] == "Online"


# ==============================================================================
# 4. КОНТЕКСТ 3: ИНЦИДЕНТЫ И АНАЛИТИКА
# ==============================================================================

class TestIncidents:
    def test_create_and_notify_201(self, ia, stock_validator):
        resp = ia.post("/incidents", json={
            "validator_id": stock_validator["id"],
            "error_type": "Перегрев (86.0°C)",
            "severity": "Критическая",
        })
        notifs = ia.get(f"/incidents/{resp.json()['id']}").json()["notifications"]
        log_resp("Создание инцидента", resp, f"уведомлений создано: {len(notifs)}")
        assert resp.status_code == 201
        assert len(notifs) == 1

    def test_duplicate_409(self, ia, stock_validator):
        ia.post("/incidents", json={
            "validator_id": stock_validator["id"],
            "error_type": "Перегрев",
            "severity": "Высокая",
        })
        resp = log_resp("Дубликат активного инцидента", ia.post("/incidents", json={
            "validator_id": stock_validator["id"],
            "error_type": "Сбой NFC",
            "severity": "Высокая",
        }))
        assert resp.status_code == 409

    def test_close_200(self, ia, stock_validator):
        inc = ia.post("/incidents", json={
            "validator_id": stock_validator["id"],
            "error_type": "Отказ NFC-ридера",
            "severity": "Высокая",
        }).json()
        resp = ia.patch(f"/incidents/{inc['id']}", json={"status": "Закрыт", "engineer_comment": "Замена ридера"})
        log_resp("Закрытие инцидента", resp, f"статус '{resp.json().get('status')}'")
        assert resp.status_code == 200

    def test_closed_immutable_400(self, ia, stock_validator):
        inc = ia.post("/incidents", json={
            "validator_id": stock_validator["id"],
            "error_type": "Перегрев",
            "severity": "Высокая",
        }).json()
        ia.patch(f"/incidents/{inc['id']}", json={"status": "Закрыт"})
        resp = log_resp("Правка закрытого инцидента", ia.patch(
            f"/incidents/{inc['id']}",
            json={"engineer_comment": "Поздний комментарий"},
        ))
        assert resp.status_code == 400

    def test_analytics_200(self, ia, stock_validator):
        inc = ia.post("/incidents", json={
            "validator_id": stock_validator["id"],
            "error_type": "Перегрев",
            "severity": "Высокая",
        }).json()
        ia.patch(f"/incidents/{inc['id']}", json={"status": "Закрыт"})
        resp = ia.get("/analytics")
        log_resp("Аналитика ремонта", resp, f"всего={resp.json()['total_incidents']}, закрыто={resp.json()['closed_incidents']}")
        assert resp.status_code == 200

    def test_delete_cascade_204(self, ia, stock_validator):
        inc = ia.post("/incidents", json={
            "validator_id": stock_validator["id"],
            "error_type": "Перегрев",
            "severity": "Высокая",
        }).json()
        resp = log_resp("Каскадное удаление инцидента", ia.delete(f"/incidents/{inc['id']}"))
        assert resp.status_code == 204
        assert ia.get("/notifications").json() == []


# ==============================================================================
# 5. API GATEWAY
# ==============================================================================

class TestGateway:
    def test_frontend_200(self):
        with TestClient(gw_main.app) as gw:
            resp = gw.get("/")
            log_resp("Выдача фронтенда /", resp, "HTML-страница отдана")
            assert resp.status_code == 200
            assert "text/html" in resp.headers["content-type"]

    def test_unknown_route_404(self):
        with TestClient(gw_main.app) as gw:
            resp = log_resp("Неизвестный маршрут", gw.get("/unknown-route"))
            assert resp.status_code == 404

    def test_health_200(self, monkeypatch):
        class FakeResp:
            status_code = 200

        async def fake_async_get(url, timeout=2.0):
            return FakeResp()

        with TestClient(gw_main.app) as gw:
            monkeypatch.setattr(gw_main.async_client, "get", fake_async_get)
            resp = gw.get("/health")
            log_resp("Health-check сервисов", resp, f"gateway={resp.json().get('gateway')}")
            assert resp.status_code == 200

    def test_openapi_200(self, monkeypatch):
        gw_main.app.openapi_schema = None
        dr_spec, ts_spec, ia_spec = dr_main.app.openapi(), ts_main.app.openapi(), ia_main.app.openapi()

        class FakeResp:
            def __init__(self, payload):
                self.status_code = 200
                self._payload = payload

            def json(self):
                return self._payload

        def fake_gw_get(url, timeout=2.0):
            if "device_registry" in url:
                return FakeResp(dr_spec)
            if "telemetry_service" in url:
                return FakeResp(ts_spec)
            if "incident_analytics" in url:
                return FakeResp(ia_spec)
            raise AssertionError(f"Unexpected URL: {url}")

        monkeypatch.setattr(gw_main.httpx, "get", fake_gw_get)

        with TestClient(gw_main.app) as gw:
            resp = gw.get("/openapi.json")
            paths_count = len(resp.json().get("paths", {}))
            log_resp("Сборка общего Swagger", resp, f"объединено {paths_count} эндпоинтов")
            assert resp.status_code == 200
            assert "/vehicles" in resp.json()["paths"]