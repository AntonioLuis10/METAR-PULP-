# -*- coding: utf-8 -*-

"""
Aplicación Streamlit para generar METAR y TAF SINTÉTICOS con Open-Meteo.

AVISO: no son informes oficiales y NO deben utilizarse para operaciones de vuelo.
"""

import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import streamlit as st

PSEUDO_ICAO = "ZZZZ"
REMARK_SAFETY = "RMK SYNTHETIC DATA NON-OFFICIAL NOT FOR OPERATIONAL FLIGHT USE"
USER_AGENT = "AeroWeatherWeb/3.0"


# ---------------------------------------------------------------------
# PETICIONES HTTP Y CONTROL DE ERRORES
# ---------------------------------------------------------------------

def request_json(url: str, timeout: int = 15, retries: int = 3) -> dict:
    """Petición HTTP con reintentos ante HTTP 429 y errores 5xx."""
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))

        except urllib.error.HTTPError as exc:
            retryable = exc.code == 429 or 500 <= exc.code <= 599
            if not retryable or attempt == retries - 1:
                raise

            retry_after = exc.headers.get("Retry-After")
            wait_seconds = 2 ** (attempt + 1)

            if retry_after:
                try:
                    wait_seconds = max(1, int(retry_after))
                except ValueError:
                    try:
                        retry_date = parsedate_to_datetime(retry_after)
                        wait_seconds = max(
                            1, (retry_date - datetime.now(timezone.utc)).total_seconds()
                        )
                    except Exception:
                        pass

            time.sleep(min(wait_seconds, 60))

        except (urllib.error.URLError, TimeoutError):
            if attempt == retries - 1:
                raise
            time.sleep(2 ** (attempt + 1))

    raise RuntimeError("No se pudo completar la petición.")


# ---------------------------------------------------------------------
# OBTENCIÓN DE DATOS (CACHE DE 10 MINUTOS)
# ---------------------------------------------------------------------

@st.cache_data(ttl=600, show_spinner=False)
def resolve_location(city_name: str):
    """Resuelve la localidad y devuelve coordenadas, elevación y etiqueta."""
    encoded_name = urllib.parse.quote(city_name.strip())
    url = (
        "https://geocoding-api.open-meteo.com/v1/search"
        f"?name={encoded_name}&count=1&language=es&format=json"
    )
    data = request_json(url, timeout=10)

    if not data.get("results"):
        raise ValueError(f"No se encontró la localidad: {city_name!r}")

    match = data["results"][0]
    label = (
        f"{match.get('name', city_name)}, "
        f"{match.get('admin1', '')} ({match.get('country_code', '')})"
    )
    return (
        float(match["latitude"]),
        float(match["longitude"]),
        float(match.get("elevation") or 0.0),
        label,
    )


@st.cache_data(ttl=600, show_spinner=False)
def fetch_open_meteo_dataset(lat: float, lon: float, elevation: float):
    """Descarga datos actuales y previsiones horarias de Open-Meteo."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "elevation": elevation,
        "current": (
            "temperature_2m,dew_point_2m,weather_code,cloud_cover,"
            "surface_pressure,pressure_msl,wind_speed_10m,wind_direction_10m,"
            "wind_gusts_10m,visibility"
        ),
        "hourly": (
            "temperature_2m,dew_point_2m,weather_code,cloud_cover,"
            "visibility,wind_speed_10m,wind_direction_10m,"
            "wind_gusts_10m,precipitation_probability"
        ),
        "wind_speed_unit": "kn",
        "forecast_days": 2,
        "timezone": "UTC",
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
    return request_json(url, timeout=20)


# ---------------------------------------------------------------------
# FUNCIONES METEOROLÓGICAS
# ---------------------------------------------------------------------

def calculate_qnh_doc9837(surface_pressure_hpa: float, elevation_m: float) -> int:
    """Estimación de QNH mediante reducción ISA simplificada."""
    factor = 1.0 - (0.0065 * elevation_m) / 288.15
    if factor <= 0:
        raise ValueError("Elevación no válida para calcular QNH.")
    return int(round(surface_pressure_hpa * math.pow(factor, -5.25588)))


def estimate_lcl_cloud_base_ft(temperature_c: float, dew_point_c: float) -> int:
    """Estimación aproximada de la base LCL en pies AGL."""
    spread = max(0.0, temperature_c - dew_point_c)
    base_feet = spread * 400.0
    return max(100, int(math.floor(base_feet / 100.0) * 100))


def map_wmo_to_icao(code: int) -> str:
    """Correspondencia simplificada de códigos WMO con descriptores METAR."""
    lookup = {
        45: "FG", 48: "FZFG",
        51: "-DZ", 53: "DZ", 55: "+DZ",
        56: "-FZDZ", 57: "+FZDZ",
        61: "-RA", 63: "RA", 65: "+RA",
        66: "-FZRA", 67: "+FZRA",
        71: "-SN", 73: "SN", 75: "+SN", 77: "SG",
        80: "-SHRA", 81: "SHRA", 82: "+SHRA",
        85: "-SHSN", 86: "+SHSN",
        95: "TSRA", 96: "+TSRA", 99: "TSGR",
    }
    return lookup.get(int(code), "")


def discretize_cloud_layer(coverage_pct: float, base_ft: int) -> str:
    """Convierte cobertura estimada en un grupo de nubosidad aproximado."""
    if coverage_pct < 10:
        return "NSC"
    tag = f"{min(max(base_ft // 100, 1), 999):03d}"
    if coverage_pct <= 25:
        return f"FEW{tag}"
    if coverage_pct <= 50:
        return f"SCT{tag}"
    if coverage_pct <= 87:
        return f"BKN{tag}"
    return f"OVC{tag}"


def format_temperatures(temp_c: float, dew_c: float) -> str:
    """Formatea temperatura y punto de rocío."""
    t_round = int(round(temp_c))
    td_round = int(round(dew_c))
    t_str = f"M{abs(t_round):02d}" if t_round < 0 else f"{t_round:02d}"
    td_str = f"M{abs(td_round):02d}" if td_round < 0 else f"{td_round:02d}"
    return f"{t_str}/{td_str}"


def format_visibility(meters: float) -> str:
    """Discretiza la visibilidad en un grupo de cuatro cifras."""
    value = max(0, int(round(meters)))
    if value >= 10000:
        return "9999"
    if value <= 50:
        return "0000"
    if value < 800:
        value = (value // 50) * 50
    elif value < 5000:
        value = (value // 100) * 100
    else:
        value = (value // 1000) * 1000
    return f"{value:04d}"


def get_cardinal(degrees: float) -> str:
    """Devuelve el punto cardinal aproximado."""
    directions = [
        "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
        "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO",
    ]
    return directions[int(round(degrees / 22.5)) % 16]


def render_wind_rose_svg(degrees: float) -> str:
    """Genera una rosa de los vientos SVG."""
    cardinal = get_cardinal(degrees)
    return f"""
    <div style="display:flex;flex-direction:column;align-items:center;justify-content:center;margin-top:6px;">
      <svg width="105" height="105" viewBox="0 0 120 120"
           style="filter:drop-shadow(0 2px 5px rgba(0,0,0,0.12));">
        <circle cx="60" cy="60" r="52" fill="#f8fafc" stroke="#cbd5e1" stroke-width="2.5"/>
        <circle cx="60" cy="60" r="42" fill="none" stroke="#e2e8f0" stroke-width="1.2" stroke-dasharray="2 3"/>
        <text x="60" y="16" text-anchor="middle" font-size="11" font-weight="bold" fill="#ef4444">N</text>
        <text x="109" y="64" text-anchor="middle" font-size="10" fill="#64748b">E</text>
        <text x="60" y="111" text-anchor="middle" font-size="10" fill="#64748b">S</text>
        <text x="12" y="64" text-anchor="middle" font-size="10" fill="#64748b">O</text>
        <g transform="rotate({degrees}, 60, 60)">
          <line x1="60" y1="20" x2="60" y2="92" stroke="#0284c7" stroke-width="3" stroke-linecap="round"/>
          <polygon points="60,100 54,86 66,86" fill="#0284c7"/>
          <circle cx="60" cy="20" r="4.5" fill="#ef4444"/>
        </g>
        <circle cx="60" cy="60" r="3.5" fill="#0f172a"/>
      </svg>
      <span style="font-size:12px;font-weight:600;color:#475569;margin-top:4px;">
        {int(round(degrees))}° ({cardinal})
      </span>
    </div>
    """


# ---------------------------------------------------------------------
# GENERACIÓN DE METAR Y TAF SINTÉTICOS
# ---------------------------------------------------------------------

def build_metar(dataset: dict, elevation: float) -> str:
    """Construye un METAR sintético con los datos actuales."""
    current = dataset["current"]
    timestamp = datetime.now(timezone.utc).strftime("%d%H%MZ")

    wind_dir = (int(round((current.get("wind_direction_10m") or 0) / 10.0) * 10) % 360) or 360
    wind_speed = int(round(current.get("wind_speed_10m", 0)))
    wind_gust = int(round(current.get("wind_gusts_10m") or 0))

    if wind_speed < 1:
        wind_block = "00000KT"
    elif wind_gust >= wind_speed + 10:
        wind_block = f"{wind_dir:03d}{wind_speed:02d}G{wind_gust:02d}KT"
    else:
        wind_block = f"{wind_dir:03d}{wind_speed:02d}KT"

    temp = current["temperature_2m"]
    dew = current["dew_point_2m"]
    weather = map_wmo_to_icao(current["weather_code"])
    cloud_base = estimate_lcl_cloud_base_ft(temp, dew)
    cloud_group = discretize_cloud_layer(current["cloud_cover"], cloud_base)
    visibility = current.get("visibility")
    if visibility is None:
        visibility = 10000
    visibility_group = format_visibility(visibility)

    is_cavok = (
        visibility >= 10000
        and weather == ""
        and (cloud_group == "NSC" or cloud_base >= 5000)
        and current["cloud_cover"] < 50
    )

    qnh = calculate_qnh_doc9837(current["surface_pressure"], elevation)
    temp_group = format_temperatures(temp, dew)

    tokens = ["METAR", PSEUDO_ICAO, timestamp, "AUTO", wind_block]
    if is_cavok:
        tokens.append("CAVOK")
    else:
        tokens.append(visibility_group)
        if weather:
            tokens.append(weather)
        tokens.append(cloud_group)

    tokens.extend([temp_group, f"Q{qnh:04d}", REMARK_SAFETY])
    return " ".join(tokens)


def build_taf(dataset: dict) -> str:
    """Construye un TAF sintético simplificado para 24 horas."""
    hourly = dataset["hourly"]
    now = datetime.now(timezone.utc)
    issue = now.strftime("%d%H%MZ")
    start = now.strftime("%d%H")
    end = datetime.fromtimestamp(now.timestamp() + 86400, timezone.utc).strftime("%d%H")

    times = hourly["time"]
    current_hour = now.replace(minute=0, second=0, microsecond=0)
    current_iso = current_hour.strftime("%Y-%m-%dT%H:%M")

    try:
        start_idx = times.index(current_iso)
    except ValueError:
        start_idx = min(
            range(len(times)),
            key=lambda i: abs(
                datetime.fromisoformat(times[i]).replace(tzinfo=timezone.utc).timestamp()
                - current_hour.timestamp()
            ),
        )

    def at(key, idx, default):
        values = hourly.get(key)
        if values is None or idx >= len(values) or values[idx] is None:
            return default
        return values[idx]

    base_dir = (int(round(at("wind_direction_10m", start_idx, 0) / 10.0) * 10) % 360) or 360
    base_speed = int(round(at("wind_speed_10m", start_idx, 0)))
    base_temp = at("temperature_2m", start_idx, 15)
    base_dew = at("dew_point_2m", start_idx, 10)
    base_cloud = discretize_cloud_layer(
        at("cloud_cover", start_idx, 0),
        estimate_lcl_cloud_base_ft(base_temp, base_dew),
    )
    base_weather = map_wmo_to_icao(at("weather_code", start_idx, 0))
    base_vis = format_visibility(at("visibility", start_idx, 10000))

    header = (
        f"TAF {PSEUDO_ICAO} {issue} {start}/{end} "
        f"{'00000' if base_speed < 1 else f'{base_dir:03d}{base_speed:02d}'}KT {base_vis}"
    )
    if base_weather:
        header += f" {base_weather}"
    header += f" {base_cloud}"
    lines = [header]

    for offset in range(3, 24, 3):
        idx = start_idx + offset
        if idx >= len(times):
            break

        weather = map_wmo_to_icao(at("weather_code", idx, 0))
        probability = at("precipitation_probability", idx, 0)

        if weather and probability >= 30:
            dt = datetime.fromisoformat(times[idx]).replace(tzinfo=timezone.utc)
            dt_end = datetime.fromtimestamp(
                min(dt.timestamp() + 10800, now.timestamp() + 86400),
                timezone.utc,
            )
            span = f"{dt.strftime('%d%H')}/{dt_end.strftime('%d%H')}"
            prefix = "PROB30 " if probability < 40 else "PROB40 " if probability < 50 else ""
            visibility = format_visibility(at("visibility", idx, 10000))
            temp = at("temperature_2m", idx, 15)
            dew = at("dew_point_2m", idx, 10)
            cloud = discretize_cloud_layer(
                at("cloud_cover", idx, 0),
                estimate_lcl_cloud_base_ft(temp, dew),
            )
            lines.append(f"  {prefix}TEMPO {span} {visibility} {weather} {cloud}")

    lines.append(f"  {REMARK_SAFETY}")
    return "\n".join(lines)


# ---------------------------------------------------------------------
# INTERFAZ STREAMLIT
# ---------------------------------------------------------------------

st.set_page_config(
    page_title="AeroWeather METAR/TAF",
    page_icon="✈️",
    layout="centered",
)

st.title("✈️ METAR & TAF sintético")
st.caption("Generador meteorológico para localidades sin estación aeronáutica.")

st.warning(
    "Los informes son sintéticos y no oficiales. "
    "No deben utilizarse para planificación ni operaciones de vuelo."
)

with st.form("weather_query_form"):
    col1, col2 = st.columns([3, 1])
    with col1:
        ciudad = st.text_input(
            "Municipio o pueblo",
            value="Pulpí",
            placeholder="Ej.: Pulpí, Vera, Cazorla...",
        )
    with col2:
        st.write("")
        st.write("")
        buscar = st.form_submit_button("Consultar", type="primary", use_container_width=True)

if buscar:
    st.session_state["consulta"] = ciudad.strip()

if "consulta" in st.session_state:
    ciudad = st.session_state["consulta"]
    if not ciudad:
        st.error("Introduce el nombre de una localidad.")
    else:
        try:
            with st.spinner("Obteniendo datos meteorológicos..."):
                lat, lon, elev, label = resolve_location(ciudad)
                data = fetch_open_meteo_dataset(lat, lon, elev)
                metar_txt = build_metar(data, elev)
                taf_txt = build_taf(data)

            st.success(
                f"📍 **{label}** | Lat: `{lat:.3f}` | Lon: `{lon:.3f}` | "
                f"Elevación: `{elev:.0f} m MSL`"
            )

            current = data["current"]
            wind_speed_kt = int(round(current.get("wind_speed_10m", 0)))
            wind_dir_deg = float(current.get("wind_direction_10m", 0))
            temp = round(current["temperature_2m"])
            dew = round(current["dew_point_2m"])
            qnh = calculate_qnh_doc9837(current["surface_pressure"], elev)

            m1, m2, m3, m4 = st.columns(4)

            with m1:
                unit = st.radio(
                    "Unidad de viento",
                    options=["kt", "km/h"],
                    horizontal=True,
                )
                if unit == "km/h":
                    st.metric("Viento", f"{round(wind_speed_kt * 1.852)} km/h")
                else:
                    st.metric("Viento", f"{wind_speed_kt} kt")
                st.markdown(render_wind_rose_svg(wind_dir_deg), unsafe_allow_html=True)

            with m2:
                st.metric("Temp. / Rocío", f"{temp} °C / {dew} °C")

            with m3:
                st.metric("QNH estimado", f"{qnh} hPa")

            with m4:
                st.metric("Nubosidad", f"{current['cloud_cover']} %")

            st.subheader("Informe METAR sintético")
            st.code(metar_txt, language="text")

            st.subheader("Pronóstico TAF sintético (24 h)")
            st.code(taf_txt, language="text")

            with st.expander("📖 Guía de símbolos METAR y TAF"):
                st.markdown("""
**1. Estructura y cabecera**
- `METAR`: informe meteorológico de observación.
- `TAF`: pronóstico de aeródromo.
- `ZZZZ`: identificador ficticio/no asignado usado aquí para señalar una localidad sintética.
- `DDHHMMZ`: día, hora y minutos en UTC.
- `AUTO`: indica observación automática en el formato aeronáutico; en esta aplicación es una etiqueta sintética.

**2. Viento**
- `dddffKT`: dirección de procedencia en grados y velocidad en nudos.
- `00000KT`: calma según el criterio simplificado del programa.
- `G`: racha de viento.

**3. Visibilidad y CAVOK**
- `9999`: visibilidad igual o superior a 10 km.
- `CAVOK`: condición que requiere simultáneamente visibilidad de al menos 10 km, ausencia de fenómenos significativos y ausencia de nubes operativamente relevantes según los criterios aplicables.

**4. Fenómenos**
- `RA`: lluvia; `DZ`: llovizna; `SN`: nieve.
- `FG`: niebla; `SH`: chubascos; `TS`: tormenta; `FZ`: engelante.
- `-`: intensidad ligera; sin signo: moderada; `+`: fuerte.

**5. Nubosidad**
- `FEW`: escasa; `SCT`: dispersa; `BKN`: fragmentada; `OVC`: cubierta.
- Los tres dígitos siguientes representan centenas de pies AGL en el formato.

**6. Temperatura y presión**
- `TT/TdTd`: temperatura y punto de rocío en °C.
- `M`: valor negativo.
- `Qxxxx`: QNH en hPa; en esta aplicación es una estimación.

**7. Evolución TAF**
- `TEMPO`: cambio temporal.
- `PROB30` / `PROB40`: probabilidad del 30-39 % / 40-49 % en esta implementación.
- Los periodos se expresan en día/hora UTC.
                """)

        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                st.error(
                    "Open-Meteo ha devuelto HTTP 429 (demasiadas peticiones). "
                    "Espera unos minutos y vuelve a intentarlo. "
                    "La aplicación ya incluye reintentos y caché."
                )
            else:
                st.error(f"Error HTTP {exc.code}: {exc.reason}")
        except urllib.error.URLError as exc:
            st.error(f"No se pudo conectar con Open-Meteo: {exc}")
        except Exception as exc:
            st.error(f"Error al procesar la solicitud: {exc}")
