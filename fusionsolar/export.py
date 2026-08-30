"""Descarga los KPIs de una o varias plantas y los aplana a filas de CSV."""

from __future__ import annotations

import csv
import logging
from datetime import date
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from .client import FusionSolarClient
from .timeranges import collect_times, from_epoch_ms, in_range

logger = logging.getLogger(__name__)

# Nombres legibles para los campos que devuelve la API. Son alias directos:
# no se calcula ni se infiere ningun valor que la API no haya enviado.
FRIENDLY_NAMES = {
    "inverter_power": "produccion_kwh",
    "ongrid_power": "exportado_red_kwh",
    "use_power": "consumo_kwh",
    "buy_power": "importado_red_kwh",
    "self_use_power": "autoconsumo_kwh",
    "selfUsePower": "autoconsumo_kwh",
    "self_provide": "autoconsumo_kwh",
    "chargeCap": "carga_bateria_kwh",
    "charge_cap": "carga_bateria_kwh",
    "dischargeCap": "descarga_bateria_kwh",
    "discharge_cap": "descarga_bateria_kwh",
    "power_profit": "ahorro",
    "theory_power": "produccion_teorica_kwh",
    "radiation_intensity": "irradiacion_kwh_m2",
    "installed_capacity": "potencia_instalada_kwp",
    "perpower_ratio": "rendimiento_especifico",
    "reduction_total_co2": "co2_evitado_t",
}

# Orden preferente de las columnas legibles en el CSV.
FRIENDLY_ORDER = [
    "produccion_kwh",
    "consumo_kwh",
    "autoconsumo_kwh",
    "exportado_red_kwh",
    "importado_red_kwh",
    "carga_bateria_kwh",
    "descarga_bateria_kwh",
    "produccion_teorica_kwh",
    "irradiacion_kwh_m2",
    "rendimiento_especifico",
    "potencia_instalada_kwp",
    "ahorro",
    "co2_evitado_t",
]

BASE_COLUMNS = ["station_code", "station_name", "granularity", "timestamp", "epoch_ms"]


def fetch_rows(
    client: FusionSolarClient,
    stations: Mapping[str, str],
    granularity: str,
    start: date,
    end: date,
    tz: ZoneInfo,
    *,
    progress: Optional[Callable[[int, int], None]] = None,
) -> List[Dict[str, Any]]:
    """Descarga el rango completo y devuelve las filas ordenadas y deduplicadas."""
    codes = list(stations.keys())
    times = collect_times(granularity, start, end, tz)
    total = len(times)
    seen: Dict[tuple, Dict[str, Any]] = {}

    for index, collect_time in enumerate(times, start=1):
        if progress:
            progress(index, total)
        blocks = client.get_kpi(granularity, codes, collect_time)
        for block in blocks:
            row = _flatten(block, stations, granularity, tz)
            if row is None:
                continue
            moment = from_epoch_ms(int(block["collectTime"]), tz)
            if not in_range(moment, granularity, start, end):
                continue
            seen[(row["station_code"], row["epoch_ms"])] = row

    rows = sorted(seen.values(), key=lambda r: (r["station_code"], r["epoch_ms"]))
    logger.info("Descargadas %d filas en %d peticiones", len(rows), total)
    return rows


def _flatten(
    block: Mapping[str, Any],
    stations: Mapping[str, str],
    granularity: str,
    tz: ZoneInfo,
) -> Optional[Dict[str, Any]]:
    collect_time = block.get("collectTime")
    if collect_time is None:
        return None
    code = block.get("stationCode") or block.get("plantCode") or ""
    moment = from_epoch_ms(int(collect_time), tz)

    row: Dict[str, Any] = {
        "station_code": code,
        "station_name": stations.get(code, ""),
        "granularity": granularity,
        "timestamp": _format_timestamp(moment, granularity),
        "epoch_ms": int(collect_time),
    }

    for key, value in (block.get("dataItemMap") or {}).items():
        column = FRIENDLY_NAMES.get(key, key)
        # Si dos claves crudas mapean al mismo alias, gana la que trae dato.
        if column in row and row[column] not in (None, ""):
            continue
        row[column] = _clean(value)
    return row


def _format_timestamp(moment, granularity: str) -> str:
    if granularity == "hour":
        return moment.strftime("%Y-%m-%d %H:%M")
    if granularity == "day":
        return moment.strftime("%Y-%m-%d")
    if granularity == "month":
        return moment.strftime("%Y-%m")
    return moment.strftime("%Y")


def _clean(value: Any) -> Any:
    """La API usa -1 y "N/A" como marcadores de "sin dato"."""
    if value in (None, "", "N/A", "NA"):
        return ""
    if isinstance(value, (int, float)) and value == -1:
        return ""
    return value


def build_columns(rows: Sequence[Mapping[str, Any]]) -> List[str]:
    """Cabecera del CSV: campos base, luego alias legibles, luego el resto."""
    present = set()
    for row in rows:
        present.update(row.keys())

    columns = list(BASE_COLUMNS)
    columns += [name for name in FRIENDLY_ORDER if name in present]
    rest = sorted(present - set(columns))
    return columns + rest


def write_csv(rows: Iterable[Mapping[str, Any]], path: str, columns: Optional[Sequence[str]] = None) -> int:
    rows = list(rows)
    if columns is None:
        columns = build_columns(rows)
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(columns), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({column: row.get(column, "") for column in columns})
    return len(rows)
