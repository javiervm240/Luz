"""Cliente de la API Northbound (OpenAPI) de Huawei FusionSolar.

La API vive bajo ``/thirdData/`` y funciona asi:

1. ``POST /thirdData/login`` con ``userName`` / ``systemCode``. La respuesta trae
   una cabecera ``XSRF-TOKEN`` que hay que reenviar en todas las llamadas
   siguientes (ademas de la cookie de sesion).
2. El resto de endpoints son POST con cuerpo JSON y responden siempre con la
   forma ``{"success": bool, "failCode": int, "message": str, "data": ...}``.
3. Hay limites de frecuencia agresivos: si se superan, la respuesta llega con
   ``failCode`` 407 y hay que esperar antes de reintentar.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

import requests

logger = logging.getLogger(__name__)

DEFAULT_HOST = "https://eu5.fusionsolar.huawei.com"

# failCodes documentados que nos interesa tratar de forma especial.
FAIL_RELOGIN = 305          # la sesion caduco, hay que volver a hacer login
FAIL_NO_SESSION = 306       # sin permiso / sesion no valida
FAIL_TOO_FREQUENT = 407     # ACCESS_FREQUENCY_IS_TOO_HIGH

FAIL_MESSAGES = {
    20001: "El sistema no reconoce la planta o el parametro enviado (stationCodes).",
    20002: "La planta no existe o la cuenta API no tiene acceso a ella.",
    20005: "Peticion invalida: revisa el formato de collectTime.",
    305: "Sesion caducada; se requiere volver a autenticarse.",
    306: "La cuenta no tiene permiso sobre ese recurso.",
    401: "Usuario o systemCode incorrectos.",
    407: "Se ha superado el limite de frecuencia de la API.",
    20400: "Numero de plantas por peticion excedido (maximo 100).",
}


class FusionSolarError(RuntimeError):
    """Error devuelto por la API o por el transporte HTTP."""

    def __init__(self, message: str, fail_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.fail_code = fail_code


class RateLimitError(FusionSolarError):
    """La API ha rechazado la peticion por exceso de frecuencia."""


class FusionSolarClient:
    """Cliente minimo y reintentable de la API Northbound."""

    def __init__(
        self,
        user: str,
        system_code: str,
        host: str = DEFAULT_HOST,
        *,
        session: Optional[requests.Session] = None,
        timeout: int = 60,
        min_interval: float = 1.0,
        max_retries: int = 4,
        rate_limit_wait: float = 60.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not user or not system_code:
            raise ValueError("Faltan las credenciales de la API (usuario / systemCode).")
        self.user = user
        self.system_code = system_code
        self.host = host.rstrip("/")
        self.session = session if session is not None else requests.Session()
        self.timeout = timeout
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.rate_limit_wait = rate_limit_wait
        self._sleep = sleep
        self._token: Optional[str] = None
        self._last_call: float = 0.0

    # ------------------------------------------------------------------ auth

    def login(self) -> None:
        """Autentica y guarda el XSRF-TOKEN de la sesion."""
        url = f"{self.host}/thirdData/login"
        payload = {"userName": self.user, "systemCode": self.system_code}
        response = self.session.post(url, json=payload, timeout=self.timeout)
        body = _json_or_error(response, url)
        if not body.get("success"):
            fail_code = body.get("failCode")
            raise FusionSolarError(
                _describe(fail_code, body.get("message"), "Login rechazado por FusionSolar"),
                fail_code,
            )
        token = response.headers.get("XSRF-TOKEN") or response.headers.get("xsrf-token")
        if not token:
            # Algunos despliegues solo devuelven la cookie.
            token = self.session.cookies.get("XSRF-TOKEN") if hasattr(self.session, "cookies") else None
        if not token:
            raise FusionSolarError("El login no devolvio XSRF-TOKEN; no se puede continuar.")
        self._token = token
        logger.info("Sesion iniciada en %s como %s", self.host, self.user)

    # ------------------------------------------------------------- transporte

    def _throttle(self) -> None:
        if self.min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_call
        if elapsed < self.min_interval:
            self._sleep(self.min_interval - elapsed)

    def post(self, path: str, payload: Dict[str, Any]) -> Any:
        """POST autenticado que devuelve el campo ``data`` de la respuesta."""
        if self._token is None:
            self.login()

        url = f"{self.host}/thirdData/{path.lstrip('/')}"
        attempt = 0
        relogged = False
        while True:
            self._throttle()
            headers = {"XSRF-TOKEN": self._token or ""}
            try:
                response = self.session.post(url, json=payload, headers=headers, timeout=self.timeout)
            except requests.RequestException as exc:
                attempt += 1
                if attempt > self.max_retries:
                    raise FusionSolarError(f"Fallo de red llamando a {path}: {exc}") from exc
                wait = 2.0 ** attempt
                logger.warning("Error de red en %s (%s); reintento en %.0fs", path, exc, wait)
                self._sleep(wait)
                continue
            finally:
                self._last_call = time.monotonic()

            body = _json_or_error(response, url)
            if body.get("success"):
                return body.get("data")

            fail_code = body.get("failCode")
            message = _describe(fail_code, body.get("message"), f"Error en {path}")

            if fail_code in (FAIL_RELOGIN, FAIL_NO_SESSION) and not relogged:
                logger.info("Sesion caducada; reautenticando")
                relogged = True
                self.login()
                continue

            if fail_code == FAIL_TOO_FREQUENT:
                attempt += 1
                if attempt > self.max_retries:
                    raise RateLimitError(message, fail_code)
                wait = self.rate_limit_wait * attempt
                logger.warning(
                    "Limite de frecuencia en %s; esperando %.0fs (intento %d/%d)",
                    path, wait, attempt, self.max_retries,
                )
                self._sleep(wait)
                continue

            raise FusionSolarError(message, fail_code)

    # ------------------------------------------------------------- endpoints

    def get_stations(self) -> List[Dict[str, Any]]:
        """Lista las plantas visibles para la cuenta API.

        Prueba primero ``/stations`` (interfaz actual, paginada) y cae a
        ``/getStationList`` (interfaz antigua) si el servidor no la soporta.
        """
        try:
            return self._get_stations_paged()
        except FusionSolarError as exc:
            logger.info("La interfaz /stations no esta disponible (%s); uso getStationList", exc)
            data = self.post("getStationList", {})
            return _normalise_stations(data or [])

    def _get_stations_paged(self) -> List[Dict[str, Any]]:
        stations: List[Dict[str, Any]] = []
        page = 1
        while True:
            data = self.post("stations", {"pageNo": page, "pageSize": 100}) or {}
            chunk = data.get("list") or []
            stations.extend(_normalise_stations(chunk))
            total = data.get("total")
            if not chunk or total is None or len(stations) >= int(total):
                break
            page += 1
        return stations

    def get_kpi(self, granularity: str, station_codes: Iterable[str], collect_time_ms: int) -> List[Dict[str, Any]]:
        """Descarga un bloque de KPIs.

        ``granularity`` es ``hour``, ``day``, ``month`` o ``year``. Cada llamada
        devuelve el bloque completo que contiene a ``collect_time_ms``: un dia de
        datos horarios, un mes de datos diarios, un anyo de datos mensuales o la
        serie anual completa.
        """
        endpoint = {
            "hour": "getKpiStationHour",
            "day": "getKpiStationDay",
            "month": "getKpiStationMonth",
            "year": "getKpiStationYear",
        }.get(granularity)
        if endpoint is None:
            raise ValueError(f"Granularidad no soportada: {granularity}")

        codes = [c for c in station_codes if c]
        if not codes:
            raise ValueError("No se ha indicado ninguna planta.")
        if len(codes) > 100:
            raise ValueError("La API admite como maximo 100 plantas por peticion.")

        payload = {"stationCodes": ",".join(codes), "collectTime": collect_time_ms}
        return self.post(endpoint, payload) or []

    def get_station_real_kpi(self, station_codes: Iterable[str]) -> List[Dict[str, Any]]:
        """KPIs en tiempo real (produccion del dia, mes y total)."""
        codes = [c for c in station_codes if c]
        if not codes:
            raise ValueError("No se ha indicado ninguna planta.")
        return self.post("getStationRealKpi", {"stationCodes": ",".join(codes)}) or []


def _json_or_error(response: requests.Response, url: str) -> Dict[str, Any]:
    if response.status_code >= 400:
        raise FusionSolarError(f"HTTP {response.status_code} en {url}: {response.text[:200]}")
    try:
        body = response.json()
    except ValueError as exc:
        raise FusionSolarError(
            f"Respuesta no JSON de {url} (¿host o region incorrectos?): {response.text[:200]}"
        ) from exc
    if not isinstance(body, dict):
        raise FusionSolarError(f"Respuesta inesperada de {url}: {body!r}")
    return body


def _describe(fail_code: Optional[int], message: Optional[str], prefix: str) -> str:
    parts = [prefix]
    if fail_code is not None:
        parts.append(f"failCode={fail_code}")
    hint = FAIL_MESSAGES.get(fail_code) if fail_code is not None else None
    if message:
        parts.append(str(message))
    if hint:
        parts.append(hint)
    return " | ".join(parts)


def _normalise_stations(raw: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Unifica los nombres de campo de las dos versiones del endpoint."""
    stations = []
    for item in raw:
        stations.append(
            {
                "code": item.get("stationCode") or item.get("plantCode") or "",
                "name": item.get("stationName") or item.get("plantName") or "",
                "capacity_kwp": item.get("capacity") or item.get("aidType") or "",
                "address": item.get("stationAddr") or item.get("plantAddress") or "",
                "grid_connection_date": item.get("gridConnectionDate") or "",
            }
        )
    return stations
