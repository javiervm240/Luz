"""Interfaz de linea de comandos.

    python -m fusionsolar stations
    python -m fusionsolar export -g day --start 2025-01-01 --end 2025-12-31 -o datos.csv
    python -m fusionsolar now
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date, timedelta
from typing import Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .client import DEFAULT_HOST, FusionSolarClient, FusionSolarError
from .export import build_columns, fetch_rows, write_csv
from .timeranges import GRANULARITIES, parse_date

logger = logging.getLogger("fusionsolar")


def load_env_file(path: str) -> None:
    """Carga un .env sencillo (KEY=VALOR) sin dependencias externas."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fusionsolar",
        description="Descarga datos de produccion y consumo de FusionSolar (API Northbound).",
    )
    parser.add_argument("--user", help="Usuario de la cuenta API (o FUSIONSOLAR_USER).")
    parser.add_argument("--system-code", help="Contrasena de la cuenta API (o FUSIONSOLAR_SYSTEM_CODE).")
    parser.add_argument("--host", help=f"Dominio de tu region (o FUSIONSOLAR_HOST). Por defecto {DEFAULT_HOST}")
    parser.add_argument("--tz", help="Zona horaria para las marcas de tiempo (o FUSIONSOLAR_TZ). Por defecto Europe/Madrid")
    parser.add_argument("--env-file", default=".env", help="Fichero con las credenciales. Por defecto .env")
    parser.add_argument("--min-interval", type=float, default=1.0, help="Segundos minimos entre peticiones. Por defecto 1.0")
    parser.add_argument("-v", "--verbose", action="store_true", help="Traza detallada.")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("stations", help="Lista las plantas visibles para la cuenta API.")

    export = sub.add_parser("export", help="Descarga una serie temporal a CSV.")
    export.add_argument("-g", "--granularity", choices=GRANULARITIES, default="day",
                        help="hour (5 min/horario), day, month o year. Por defecto day.")
    export.add_argument("--start", help="Fecha inicial (YYYY-MM-DD, YYYY-MM o YYYY).")
    export.add_argument("--end", help="Fecha final incluida. Por defecto hoy.")
    export.add_argument("-s", "--stations", help="Codigos de planta separados por comas. Por defecto, todas.")
    export.add_argument("-o", "--out", help="Fichero de salida. Por defecto fusionsolar_<granularidad>.csv")
    export.add_argument("--format", choices=("csv", "json"), default="csv", help="Formato de salida.")

    now = sub.add_parser("now", help="KPIs en tiempo real (dia, mes y total acumulados).")
    now.add_argument("-s", "--stations", help="Codigos de planta separados por comas. Por defecto, todas.")

    return parser


def make_client(args: argparse.Namespace) -> FusionSolarClient:
    user = args.user or os.environ.get("FUSIONSOLAR_USER")
    system_code = args.system_code or os.environ.get("FUSIONSOLAR_SYSTEM_CODE")
    host = args.host or os.environ.get("FUSIONSOLAR_HOST") or DEFAULT_HOST
    if not user or not system_code:
        raise SystemExit(
            "Faltan credenciales. Copia .env.example a .env y rellena FUSIONSOLAR_USER y "
            "FUSIONSOLAR_SYSTEM_CODE, o pasalos con --user / --system-code."
        )
    return FusionSolarClient(user, system_code, host, min_interval=args.min_interval)


def resolve_tz(args: argparse.Namespace) -> ZoneInfo:
    name = args.tz or os.environ.get("FUSIONSOLAR_TZ") or "Europe/Madrid"
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        raise SystemExit(f"Zona horaria desconocida: {name}")


def resolve_stations(client: FusionSolarClient, selection: Optional[str]) -> Dict[str, str]:
    """Devuelve {codigo: nombre} de las plantas a consultar."""
    available = {s["code"]: s["name"] for s in client.get_stations() if s["code"]}
    if not available:
        raise SystemExit("La cuenta API no ve ninguna planta. Revisa los permisos en el portal.")
    if not selection:
        return available

    chosen: Dict[str, str] = {}
    for code in [c.strip() for c in selection.split(",") if c.strip()]:
        if code not in available:
            logger.warning("La planta %s no aparece en la cuenta; la pido igualmente", code)
        chosen[code] = available.get(code, "")
    return chosen


def default_start(granularity: str, end: date) -> date:
    if granularity == "hour":
        return end - timedelta(days=6)
    if granularity == "day":
        return date(end.year, 1, 1)
    if granularity == "month":
        return date(end.year - 4, 1, 1)
    return date(end.year - 20, 1, 1)


def cmd_stations(client: FusionSolarClient) -> int:
    stations = client.get_stations()
    if not stations:
        print("No hay plantas asociadas a esta cuenta API.")
        return 1
    width = max(len(s["code"]) for s in stations)
    print(f"{'CODIGO'.ljust(width)}  POTENCIA(kWp)  NOMBRE")
    for station in stations:
        print(f"{station['code'].ljust(width)}  {str(station['capacity_kwp']).rjust(12)}  {station['name']}")
    return 0


def cmd_now(client: FusionSolarClient, selection: Optional[str]) -> int:
    stations = resolve_stations(client, selection)
    data = client.get_station_real_kpi(stations.keys())
    for block in data:
        code = block.get("stationCode", "")
        items = block.get("dataItemMap") or {}
        print(f"{stations.get(code, code)} ({code})")
        print(f"  Produccion hoy .... {items.get('day_power', '?')} kWh")
        print(f"  Produccion mes .... {items.get('month_power', '?')} kWh")
        print(f"  Produccion total .. {items.get('total_power', '?')} kWh")
        print(f"  Estado ............ {items.get('real_health_state', '?')}")
    return 0


def cmd_export(client: FusionSolarClient, args: argparse.Namespace, tz: ZoneInfo) -> int:
    end = parse_date(args.end) if args.end else date.today()
    start = parse_date(args.start) if args.start else default_start(args.granularity, end)
    if start > end:
        raise SystemExit("La fecha inicial es posterior a la final.")

    stations = resolve_stations(client, args.stations)
    print(f"Plantas: {', '.join(f'{n or c} ({c})' for c, n in stations.items())}")
    print(f"Rango: {start} -> {end} ({args.granularity})")

    def progress(done: int, total: int) -> None:
        print(f"\r  Descargando {done}/{total} peticiones...", end="", file=sys.stderr, flush=True)

    rows = fetch_rows(client, stations, args.granularity, start, end, tz, progress=progress)
    print("", file=sys.stderr)

    if not rows:
        print("La API no ha devuelto datos para ese rango.")
        return 1

    out = args.out or f"fusionsolar_{args.granularity}.{args.format}"
    if args.format == "json":
        with open(out, "w", encoding="utf-8") as handle:
            json.dump(rows, handle, ensure_ascii=False, indent=2)
    else:
        write_csv(rows, out, build_columns(rows))

    print(f"{len(rows)} filas escritas en {out}")
    _summary(rows)
    return 0


def _summary(rows: Sequence[dict]) -> None:
    """Totales rapidos para comprobar de un vistazo que los datos cuadran."""
    for column, label in (("produccion_kwh", "Produccion"), ("consumo_kwh", "Consumo"),
                          ("exportado_red_kwh", "Exportado a red"), ("importado_red_kwh", "Importado de red")):
        values = [_as_float(row.get(column)) for row in rows]
        values = [v for v in values if v is not None]
        if values:
            print(f"  {label}: {sum(values):,.2f} kWh")


def _as_float(value) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(message)s",
    )
    load_env_file(args.env_file)

    client = make_client(args)
    try:
        if args.command == "stations":
            return cmd_stations(client)
        if args.command == "now":
            return cmd_now(client, args.stations)
        return cmd_export(client, args, resolve_tz(args))
    except FusionSolarError as exc:
        print(f"Error de FusionSolar: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrumpido.", file=sys.stderr)
        return 130
