"""Prueba de extremo a extremo del CLI contra un servidor FusionSolar simulado."""

import csv
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fusionsolar.cli import main

TZ = ZoneInfo("Europe/Madrid")


def epoch_ms(year, month, day):
    return int(datetime(year, month, day, tzinfo=TZ).timestamp() * 1000)


class Handler(BaseHTTPRequestHandler):
    """Imita las respuestas de /thirdData: login con XSRF-TOKEN, stations y KPIs."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length) or "{}")
        path = self.path.rsplit("/", 1)[-1]
        headers = {}

        if path == "login":
            body = {"success": True, "failCode": 0}
            headers["XSRF-TOKEN"] = "token-de-prueba"
        elif self.headers.get("XSRF-TOKEN") != "token-de-prueba":
            body = {"success": False, "failCode": 305, "message": "relogin"}
        elif path == "stations":
            body = {"success": True, "failCode": 0, "data": {"total": 1, "list": [
                {"plantCode": "NE=101", "plantName": "Casa", "capacity": 4.6},
            ]}}
        elif path == "getKpiStationDay":
            month = datetime.fromtimestamp(payload["collectTime"] / 1000, TZ).month
            body = {"success": True, "failCode": 0, "data": [
                {"stationCode": "NE=101", "collectTime": epoch_ms(2025, month, day),
                 "dataItemMap": {"inverter_power": 10.0 + day, "use_power": 8.0,
                                 "ongrid_power": 4.0, "buy_power": 1.0,
                                 "power_profit": 2.5, "theory_power": -1}}
                for day in (1, 2, 3)
            ]}
        else:
            body = {"success": False, "failCode": 20001, "message": "endpoint desconocido"}

        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestCliEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        cls.host = f"http://127.0.0.1:{cls.server.server_port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def run_cli(self, *args):
        return main(["--user", "u", "--system-code", "c", "--host", self.host,
                     "--env-file", "/dev/null", "--min-interval", "0", *args])

    def test_listado_de_plantas(self):
        self.assertEqual(self.run_cli("stations"), 0)

    def test_export_diario_escribe_csv_utilizable(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "datos.csv")
            code = self.run_cli("export", "-g", "day", "--start", "2025-01-01",
                                "--end", "2025-02-28", "-o", out)
            self.assertEqual(code, 0)
            with open(out, encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))

        self.assertEqual(len(rows), 6)  # 3 dias x 2 meses
        self.assertEqual(rows[0]["station_code"], "NE=101")
        self.assertEqual(rows[0]["station_name"], "Casa")
        self.assertEqual(rows[0]["timestamp"], "2025-01-01")
        self.assertEqual(rows[0]["produccion_kwh"], "11.0")
        self.assertEqual(rows[0]["consumo_kwh"], "8.0")
        self.assertEqual(rows[0]["exportado_red_kwh"], "4.0")
        self.assertEqual(rows[0]["importado_red_kwh"], "1.0")
        self.assertEqual(rows[0]["produccion_teorica_kwh"], "")  # el -1 se limpia

    def test_export_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "datos.json")
            self.assertEqual(self.run_cli("export", "-g", "day", "--start", "2025-01",
                                          "--end", "2025-01-31", "-o", out, "--format", "json"), 0)
            with open(out, encoding="utf-8") as handle:
                rows = json.load(handle)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["produccion_kwh"], 11.0)

    def test_planta_filtrada_por_codigo(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "datos.csv")
            self.assertEqual(self.run_cli("export", "-g", "day", "--start", "2025-01-01",
                                          "--end", "2025-01-31", "-s", "NE=101", "-o", out), 0)
            with open(out, encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
        self.assertEqual({row["station_code"] for row in rows}, {"NE=101"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
