"""Calculo de las peticiones necesarias para cubrir un rango de fechas.

Cada endpoint KPI de FusionSolar devuelve el bloque completo que contiene al
``collectTime`` enviado:

* ``hour``  -> las 24 horas del dia indicado          => una peticion por dia
* ``day``   -> todos los dias del mes indicado        => una peticion por mes
* ``month`` -> todos los meses del anyo indicado      => una peticion por anyo
* ``year``  -> la serie anual completa                => una unica peticion
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import List
from zoneinfo import ZoneInfo

GRANULARITIES = ("hour", "day", "month", "year")


def parse_date(value: str) -> date:
    """Acepta ``YYYY-MM-DD``, ``YYYY-MM`` y ``YYYY``."""
    value = value.strip()
    for fmt, expand in (("%Y-%m-%d", None), ("%Y-%m", "month"), ("%Y", "year")):
        try:
            parsed = datetime.strptime(value, fmt).date()
        except ValueError:
            continue
        return parsed
    raise ValueError(f"Fecha no valida: {value!r}. Usa YYYY-MM-DD, YYYY-MM o YYYY.")


def to_epoch_ms(moment: datetime, tz: ZoneInfo) -> int:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz)
    return int(moment.timestamp() * 1000)


def from_epoch_ms(value: int, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(value / 1000, tz)


def _noon(day: date, tz: ZoneInfo) -> int:
    """Mediodia local del dia dado, en epoch ms.

    Se usa el mediodia (y no medianoche) para que un cambio de hora estacional
    nunca desplace el timestamp al dia anterior o siguiente.
    """
    return to_epoch_ms(datetime.combine(day, time(12, 0)), tz)


def collect_times(granularity: str, start: date, end: date, tz: ZoneInfo) -> List[int]:
    """Timestamps (epoch ms) a enviar como ``collectTime`` para cubrir el rango."""
    if granularity not in GRANULARITIES:
        raise ValueError(f"Granularidad no soportada: {granularity}")
    if end < start:
        raise ValueError("La fecha final es anterior a la inicial.")

    if granularity == "hour":
        return [_noon(d, tz) for d in _iter_days(start, end)]

    if granularity == "day":
        return [_noon(d, tz) for d in _iter_month_starts(start, end)]

    if granularity == "month":
        return [_noon(date(year, 7, 1), tz) for year in range(start.year, end.year + 1)]

    # year: una sola peticion devuelve toda la serie historica
    return [_noon(date(end.year, 7, 1), tz)]


def _iter_days(start: date, end: date):
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def _iter_month_starts(start: date, end: date):
    current = start.replace(day=1)
    last = end.replace(day=1)
    while current <= last:
        yield current
        if current.month == 12:
            current = current.replace(year=current.year + 1, month=1)
        else:
            current = current.replace(month=current.month + 1)


def in_range(moment: datetime, granularity: str, start: date, end: date) -> bool:
    """Filtra los puntos devueltos que caen fuera del rango pedido."""
    day = moment.date()
    if granularity in ("hour", "day"):
        return start <= day <= end
    if granularity == "month":
        return (day.year, day.month) >= (start.year, start.month) and (day.year, day.month) <= (end.year, end.month)
    return start.year <= day.year <= end.year
