# Luz — descarga de datos de FusionSolar

Herramienta de línea de comandos para descargar el histórico de **producción y
consumo** de una planta solar Huawei (FusionSolar) a CSV o JSON, usando la API
oficial *Northbound* (`/thirdData/`).

Sin dependencias más allá de `requests`.

---

## 1. Consigue las credenciales de la API

La API **no** usa el usuario y la contraseña con los que entras al portal. Hace
falta una cuenta de tipo *Northbound* (usuario + `systemCode`):

1. Entra en <https://fusionsolar.huawei.com> con una cuenta que tenga permisos de
   administrador sobre la planta.
2. Ve a **Sistema → Gestión de compañías → Gestión Northbound** (en algunas
   versiones: *Configuración del sistema → Gestión de API de terceros* /
   *Northbound Management*).
3. Crea un usuario nuevo, marca **API de terceros**, asigna tu planta y guarda el
   usuario y el código de sistema (`systemCode`) que te dé.

> Si tu instalación es residencial y no ves ese menú, la cuenta no es de
> administrador: pídele a tu instalador que te dé permisos de propietario o que
> cree él la cuenta API. Es un trámite habitual y gratuito.

Anota también el **dominio de tu región**, que es el de la URL con la que entras
al portal: `https://eu5.fusionsolar.huawei.com` (Europa), `sg5`, `intl`, etc.

## 2. Configura el proyecto

```bash
git clone https://github.com/javiervm240/Luz.git
cd Luz
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env    # y rellena tus credenciales
```

El fichero `.env` está en `.gitignore`: no se sube al repositorio.

## 3. Úsala

**Ver tus plantas** (necesitas el código para el resto de comandos, aunque por
defecto se descargan todas):

```bash
python -m fusionsolar stations
```

```
CODIGO     POTENCIA(kWp)  NOMBRE
NE=1234567           4.6  Casa
```

**Producción y consumo diarios de todo un año:**

```bash
python -m fusionsolar export -g day --start 2025-01-01 --end 2025-12-31 -o 2025_diario.csv
```

**Detalle intradiario de la última semana:**

```bash
python -m fusionsolar export -g hour --start 2026-08-24 --end 2026-08-30 -o semana.csv
```

**Resumen mensual de los últimos años y serie anual completa:**

```bash
python -m fusionsolar export -g month --start 2021 --end 2026 -o mensual.csv
python -m fusionsolar export -g year -o anual.csv
```

**Estado ahora mismo:**

```bash
python -m fusionsolar now
```

Opciones útiles: `-s NE=1234567` (una planta concreta), `--format json`,
`--tz Atlantic/Canary`, `--min-interval 2` (para respetar mejor los límites de la
API), `-v` (traza detallada).

## 4. Qué contiene el CSV

Cada fila es una planta y un instante. Las primeras columnas son siempre:

| Columna | Contenido |
|---|---|
| `station_code` | Código de la planta |
| `station_name` | Nombre de la planta |
| `granularity` | `hour`, `day`, `month` o `year` |
| `timestamp` | Marca de tiempo en la zona horaria configurada |
| `epoch_ms` | La misma marca en milisegundos desde epoch |

Después van las métricas, con el nombre original de la API traducido a algo
legible. Son **alias directos**: no se calcula ni se estima ningún valor que la
API no haya enviado.

| Columna | Campo de la API | Significado |
|---|---|---|
| `produccion_kwh` | `inverter_power` | Energía generada por el inversor |
| `consumo_kwh` | `use_power` | Consumo de la vivienda/instalación |
| `autoconsumo_kwh` | `self_use_power` | Producción consumida in situ |
| `exportado_red_kwh` | `ongrid_power` | Energía vertida a la red |
| `importado_red_kwh` | `buy_power` | Energía comprada a la red |
| `carga_bateria_kwh` | `chargeCap` | Carga de batería |
| `descarga_bateria_kwh` | `dischargeCap` | Descarga de batería |
| `produccion_teorica_kwh` | `theory_power` | Producción teórica |
| `irradiacion_kwh_m2` | `radiation_intensity` | Irradiación |
| `rendimiento_especifico` | `perpower_ratio` | kWh por kWp instalado |
| `ahorro` | `power_profit` | Ingreso/ahorro en la moneda de la planta |
| `co2_evitado_t` | `reduction_total_co2` | CO₂ evitado |

**Qué columnas verás depende de tu instalación.** Las de consumo, red y batería
sólo llegan si la planta tiene medidor inteligente (*Smart Power Sensor*) o
batería dados de alta en FusionSolar; una instalación sólo de inversor devuelve
únicamente producción. Cualquier campo que la API envíe y no esté en la tabla se
vuelca igualmente al CSV con su nombre original, así que no se pierde nada.

Los marcadores de "sin dato" de Huawei (`-1`, `N/A`) se escriben como celda
vacía, para que las hojas de cálculo no los sumen como si fueran medidas reales.

## 5. Límites de la API

FusionSolar limita la frecuencia de llamadas de forma bastante estricta
(típicamente un login cada pocos minutos y unas pocas consultas KPI por minuto).
La herramienta ya lo tiene en cuenta:

- espera `--min-interval` segundos entre peticiones (1 s por defecto);
- ante un `failCode 407` (frecuencia excesiva) espera y reintenta con espera
  creciente;
- ante un `failCode 305` (sesión caducada) vuelve a autenticarse y reintenta;
- reintenta los fallos de red con retroceso exponencial.

Aun así, un histórico horario largo son muchas peticiones (una por día). Si te
topas con el límite, sube `--min-interval` y descarga por trozos.

Cada llamada cubre todas las plantas a la vez (hasta 100), así que tener varias
plantas no multiplica el número de peticiones.

## 6. Pruebas

```bash
python -m unittest discover -s tests -v
```

Las pruebas no tocan internet: simulan la API con una sesión falsa y con un
servidor HTTP local que imita `/thirdData/`.

## Estructura

```
fusionsolar/
  client.py      Cliente HTTP: login, XSRF-TOKEN, reintentos y límites
  timeranges.py  Qué peticiones hacen falta para cubrir un rango de fechas
  export.py      Aplanado de la respuesta a filas y escritura de CSV/JSON
  cli.py         Comandos stations / export / now
tests/           Pruebas offline y de extremo a extremo
```
