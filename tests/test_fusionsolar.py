"""Pruebas offline: la API se sustituye por una sesion falsa."""

import os
import sys
import tempfile
import unittest
from datetime import date
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fusionsolar.client import FusionSolarClient, FusionSolarError, RateLimitError
from fusionsolar.export import build_columns, fetch_rows, write_csv
from fusionsolar.timeranges import collect_times, from_epoch_ms, in_range, parse_date

TZ = ZoneInfo("Europe/Madrid")


class FakeResponse:
    def __init__(self, body, status_code=200, headers=None):
        self._body = body
        self.status_code = status_code
        self.headers = headers or {}
        self.text = str(body)

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeSession:
    """Devuelve respuestas encoladas por endpoint y registra las llamadas."""

    def __init__(self, responses):
        self.responses = {k: list(v) for k, v in responses.items()}
        self.calls = []
        self.cookies = {}

    def post(self, url, json=None, headers=None, timeout=None):
        endpoint = url.rsplit("/", 1)[-1]
        self.calls.append((endpoint, json, (headers or {}).get("XSRF-TOKEN")))
        queue = self.responses.get(endpoint)
        if not queue:
            raise AssertionError(f"Llamada inesperada a {endpoint}")
        return queue.pop(0) if len(queue) > 1 else queue[0]


def ok(data):
    return FakeResponse({"success": True, "failCode": 0, "data": data})


def fail(code, message="nope"):
    return FakeResponse({"success": False, "failCode": code, "message": message})


LOGIN_OK = FakeResponse({"success": True, "failCode": 0}, headers={"XSRF-TOKEN": "tok-1"})


def make_client(responses, **kwargs):
    session = FakeSession(responses)
    client = FusionSolarClient(
        "user", "code", "https://eu5.fusionsolar.huawei.com",
        session=session, min_interval=0, rate_limit_wait=0,
        sleep=lambda _s: None, **kwargs
    )
    return client, session


class TestClient(unittest.TestCase):
    def test_login_envia_token_en_las_siguientes_llamadas(self):
        client, session = make_client({"login": [LOGIN_OK], "getStationList": [ok([])]})
        client.post("getStationList", {})
        self.assertEqual(session.calls[0][0], "login")
        self.assertEqual(session.calls[1][2], "tok-1")

    def test_login_fallido_explica_el_failcode(self):
        client, _ = make_client({"login": [fail(401)]})
        with self.assertRaises(FusionSolarError) as ctx:
            client.login()
        self.assertIn("401", str(ctx.exception))
        self.assertIn("systemCode", str(ctx.exception))

    def test_sesion_caducada_reautentica_y_reintenta(self):
        login2 = FakeResponse({"success": True, "failCode": 0}, headers={"XSRF-TOKEN": "tok-2"})
        client, session = make_client({
            "login": [LOGIN_OK, login2],
            "getKpiStationDay": [fail(305), ok([{"collectTime": 1}])],
        })
        data = client.get_kpi("day", ["NE=1"], 1)
        self.assertEqual(data, [{"collectTime": 1}])
        self.assertEqual([c[0] for c in session.calls],
                         ["login", "getKpiStationDay", "login", "getKpiStationDay"])
        self.assertEqual(session.calls[-1][2], "tok-2")

    def test_limite_de_frecuencia_reintenta_y_acaba_fallando(self):
        client, session = make_client(
            {"login": [LOGIN_OK], "getKpiStationDay": [fail(407)]}, max_retries=2
        )
        with self.assertRaises(RateLimitError):
            client.get_kpi("day", ["NE=1"], 1)
        self.assertEqual(sum(1 for c in session.calls if c[0] == "getKpiStationDay"), 3)

    def test_error_no_recuperable_no_reintenta(self):
        client, session = make_client({"login": [LOGIN_OK], "getKpiStationDay": [fail(20002)]})
        with self.assertRaises(FusionSolarError):
            client.get_kpi("day", ["NE=1"], 1)
        self.assertEqual(sum(1 for c in session.calls if c[0] == "getKpiStationDay"), 1)

    def test_respuesta_no_json_da_error_claro(self):
        client, _ = make_client({"login": [FakeResponse(ValueError("html"), headers={})]})
        with self.assertRaises(FusionSolarError) as ctx:
            client.login()
        self.assertIn("region", str(ctx.exception))

    def test_stations_pagina_y_normaliza_campos(self):
        page1 = ok({"total": 3, "list": [
            {"plantCode": "NE=1", "plantName": "Casa", "capacity": 4.5},
            {"plantCode": "NE=2", "plantName": "Nave", "capacity": 10},
        ]})
        page2 = ok({"total": 3, "list": [{"plantCode": "NE=3", "plantName": "Finca", "capacity": 2}]})
        client, _ = make_client({"login": [LOGIN_OK], "stations": [page1, page2]})
        stations = client.get_stations()
        self.assertEqual([s["code"] for s in stations], ["NE=1", "NE=2", "NE=3"])
        self.assertEqual(stations[0]["name"], "Casa")
        self.assertEqual(stations[0]["capacity_kwp"], 4.5)

    def test_stations_cae_al_endpoint_antiguo(self):
        client, session = make_client({
            "login": [LOGIN_OK],
            "stations": [fail(20001)],
            "getStationList": [ok([{"stationCode": "NE=9", "stationName": "Vieja", "capacity": 3}])],
        })
        stations = client.get_stations()
        self.assertEqual(stations[0]["code"], "NE=9")
        self.assertIn("getStationList", [c[0] for c in session.calls])

    def test_rechaza_mas_de_cien_plantas(self):
        client, _ = make_client({"login": [LOGIN_OK]})
        with self.assertRaises(ValueError):
            client.get_kpi("day", [f"NE={i}" for i in range(101)], 1)


class TestTimeRanges(unittest.TestCase):
    def test_parse_date_admite_tres_formatos(self):
        self.assertEqual(parse_date("2025-03-07"), date(2025, 3, 7))
        self.assertEqual(parse_date("2025-03"), date(2025, 3, 1))
        self.assertEqual(parse_date("2025"), date(2025, 1, 1))
        with self.assertRaises(ValueError):
            parse_date("07/03/2025")

    def test_una_peticion_por_dia_en_granularidad_horaria(self):
        times = collect_times("hour", date(2025, 6, 1), date(2025, 6, 5), TZ)
        self.assertEqual(len(times), 5)
        self.assertEqual(from_epoch_ms(times[0], TZ).date(), date(2025, 6, 1))

    def test_una_peticion_por_mes_en_granularidad_diaria(self):
        times = collect_times("day", date(2025, 1, 20), date(2025, 4, 2), TZ)
        self.assertEqual([from_epoch_ms(t, TZ).month for t in times], [1, 2, 3, 4])

    def test_el_cambio_de_hora_no_desplaza_el_dia(self):
        # 30/03/2025: cambio a horario de verano en Espanya.
        for day in (date(2025, 3, 30), date(2025, 10, 26)):
            times = collect_times("hour", day, day, TZ)
            self.assertEqual(from_epoch_ms(times[0], TZ).date(), day)

    def test_year_hace_una_sola_peticion(self):
        self.assertEqual(len(collect_times("year", date(2015, 1, 1), date(2025, 1, 1), TZ)), 1)

    def test_rango_invertido_falla(self):
        with self.assertRaises(ValueError):
            collect_times("day", date(2025, 5, 1), date(2025, 4, 1), TZ)

    def test_in_range_filtra_por_granularidad(self):
        moment = from_epoch_ms(collect_times("day", date(2025, 3, 15), date(2025, 3, 15), TZ)[0], TZ)
        self.assertTrue(in_range(moment, "day", date(2025, 3, 1), date(2025, 3, 31)))
        self.assertFalse(in_range(moment, "day", date(2025, 3, 5), date(2025, 3, 10)))


def kpi_block(code, moment, **items):
    return {
        "stationCode": code,
        "collectTime": int(moment.timestamp() * 1000),
        "dataItemMap": items,
    }


class FakeClient:
    """Sustituye a FusionSolarClient en las pruebas de exportacion."""

    def __init__(self, blocks_por_llamada):
        self.blocks = list(blocks_por_llamada)
        self.requested = []

    def get_kpi(self, granularity, codes, collect_time):
        self.requested.append((granularity, tuple(codes), collect_time))
        return self.blocks.pop(0) if self.blocks else []


class TestExport(unittest.TestCase):
    def _client_marzo(self):
        from datetime import datetime
        d1 = datetime(2025, 3, 1, 0, 0, tzinfo=TZ)
        d2 = datetime(2025, 3, 2, 0, 0, tzinfo=TZ)
        fuera = datetime(2025, 3, 20, 0, 0, tzinfo=TZ)
        return FakeClient([[
            kpi_block("NE=1", d1, inverter_power=12.5, use_power=9.1, ongrid_power=5.0, buy_power=1.6),
            kpi_block("NE=1", d2, inverter_power=14.0, use_power=8.0, ongrid_power=6.5, buy_power=0.5),
            kpi_block("NE=1", fuera, inverter_power=99.0),
        ]])

    def test_renombra_campos_y_filtra_el_rango(self):
        client = self._client_marzo()
        rows = fetch_rows(client, {"NE=1": "Casa"}, "day", date(2025, 3, 1), date(2025, 3, 2), TZ)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["produccion_kwh"], 12.5)
        self.assertEqual(rows[0]["consumo_kwh"], 9.1)
        self.assertEqual(rows[0]["exportado_red_kwh"], 5.0)
        self.assertEqual(rows[0]["importado_red_kwh"], 1.6)
        self.assertEqual(rows[0]["station_name"], "Casa")
        self.assertEqual(rows[0]["timestamp"], "2025-03-01")

    def test_marcadores_de_sin_dato_quedan_vacios(self):
        from datetime import datetime
        client = FakeClient([[kpi_block(
            "NE=1", datetime(2025, 3, 1, tzinfo=TZ), inverter_power=-1, use_power="N/A", ongrid_power=0.0
        )]])
        rows = fetch_rows(client, {"NE=1": "Casa"}, "day", date(2025, 3, 1), date(2025, 3, 1), TZ)
        self.assertEqual(rows[0]["produccion_kwh"], "")
        self.assertEqual(rows[0]["consumo_kwh"], "")
        self.assertEqual(rows[0]["exportado_red_kwh"], 0.0)

    def test_deduplica_bloques_repetidos(self):
        from datetime import datetime
        block = kpi_block("NE=1", datetime(2025, 3, 1, tzinfo=TZ), inverter_power=3.0)
        client = FakeClient([[block], [block]])
        rows = fetch_rows(client, {"NE=1": ""}, "hour", date(2025, 3, 1), date(2025, 3, 2), TZ)
        self.assertEqual(len(rows), 1)

    def test_columnas_ponen_delante_las_legibles(self):
        client = self._client_marzo()
        rows = fetch_rows(client, {"NE=1": "Casa"}, "day", date(2025, 3, 1), date(2025, 3, 2), TZ)
        columns = build_columns(rows)
        self.assertEqual(columns[:5],
                         ["station_code", "station_name", "granularity", "timestamp", "epoch_ms"])
        self.assertEqual(columns[5], "produccion_kwh")
        self.assertEqual(columns[6], "consumo_kwh")

    def test_csv_conserva_valores_y_cabecera(self):
        client = self._client_marzo()
        rows = fetch_rows(client, {"NE=1": "Casa"}, "day", date(2025, 3, 1), date(2025, 3, 2), TZ)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out.csv")
            written = write_csv(rows, path)
            self.assertEqual(written, 2)
            with open(path, encoding="utf-8") as handle:
                lines = handle.read().strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("produccion_kwh", lines[0])
        self.assertIn("12.5", lines[1])

    def test_una_peticion_cubre_varias_plantas(self):
        client = FakeClient([[]])
        fetch_rows(client, {"NE=1": "A", "NE=2": "B"}, "day", date(2025, 3, 1), date(2025, 3, 5), TZ)
        self.assertEqual(len(client.requested), 1)
        self.assertEqual(client.requested[0][1], ("NE=1", "NE=2"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
