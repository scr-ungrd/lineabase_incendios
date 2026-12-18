"""
Preprocesamiento de detecciones de incendios para el visor de línea base (PND).
Lee incendios.csv (o .parquet), municipios y departamentos simplificados,
y genera datos_visor.json con un cubo agregado + geometrías livianas.

Uso (desde la carpeta que contiene los insumos y visor_template.html):
    python preparar_datos_visor.py
o indicando rutas:
    python preparar_datos_visor.py <carpeta_entrada> <salida.html>
Genera el visor final (HTML con los datos incrustados) y datos_visor.json.
Requiere: pandas, shapely, pyproj  (pyarrow solo si se usa el .parquet)
"""
import json, sys, os, datetime, urllib.request
import numpy as np, pandas as pd
from shapely.geometry import shape, mapping
from pyproj import Geod

HERE = os.path.dirname(os.path.abspath(__file__))
IN = sys.argv[1] if len(sys.argv) > 1 else HERE
OUT_HTML = sys.argv[2] if len(sys.argv) > 2 else os.path.join(IN, "visor_linea_base_incendios.html")
OUT = os.path.join(os.path.dirname(os.path.abspath(OUT_HTML)), "datos_visor.json")
TEMPLATE = os.path.join(HERE, "visor_template.html")
TOL_MUN, TOL_DEP = 0.004, 0.006          # simplificación (grados)
AREA_CAP_Q = 0.999                       # winsorización del área por evento

# Tipos que no corresponden a quema de vegetación (falsos positivos / fuentes fijas)
NO_VEG = {"steel", "industry", "sun", "solar", "falseDetection", "factory", "processing",
          "volcano", "cement", "structure", "hotStone", "flare"}
CONF = ["insufficient_data", "low", "medium", "high", "very_high"]

cols = ["id", "lon", "lat", "area", "fire_confidence", "type_string", "algorithms",
        "oldest_acquisition", "cod_muni", "cod_depto"]
pq = os.path.join(IN, "incendios.parquet")
try:
    df = pd.read_parquet(pq, columns=cols)
except Exception:
    df = pd.read_csv(os.path.join(IN, "incendios.csv"), usecols=cols)

df = df.drop_duplicates("id")
t = pd.to_datetime(df.oldest_acquisition.str[:19], errors="coerce")
df["y"], df["mo"] = t.dt.year, t.dt.month
df = df.dropna(subset=["y"])

alg = df.algorithms.fillna("")
bits = (alg.str.contains("VIIRS").astype(int) * 1 + alg.str.contains("MODIS").astype(int) * 2
        + alg.str.contains("GOES|EUMETSAT").astype(int) * 4 + alg.str.contains("OT-").astype(int) * 8
        + alg.str.contains("SENTINEL|FRP-PIXEL").astype(int) * 16)
df["s"] = bits
df["c"] = df.fire_confidence.map({k: i for i, k in enumerate(CONF)}).fillna(0).astype(int)
df["x"] = df.type_string.isin(NO_VEG).astype(int)
cap = df.area.quantile(AREA_CAP_Q)
df["a"] = df.area.clip(upper=cap)

# --- Geometrías
geod = Geod(ellps="WGS84")
def load(path, code, name, tol, extra=None):
    gj = json.load(open(path, encoding="utf-8"))
    out = []
    for f in gj["features"]:
        g = shape(f["geometry"])
        akm2 = abs(geod.geometry_area_perimeter(g)[0]) / 1e6
        gs = g.simplify(tol, preserve_topology=True)
        geo = json.loads(json.dumps(mapping(gs)), parse_float=lambda v: round(float(v), 4))
        p = {"k": f["properties"][code], "n": f["properties"][name], "km2": round(akm2, 1)}
        if extra: p["d"] = f["properties"][extra]
        out.append({"type": "Feature", "properties": p, "geometry": geo})
    return out

mun = load(os.path.join(IN, "municipios_simplificado.geojson"), "MpCodigo", "MpNombre", TOL_MUN, "Depto")
dep = load(os.path.join(IN, "departamentos_simplificado.geojson"), "DeCodigo", "DeNombre", TOL_DEP)
# --- Regiones pluviométricas
# Por defecto: aproximación por regiones naturales y régimen de lluvias (IDEAM).
# Si existe regiones_pluviometricas.csv (columnas: codigo municipio, region),
# por ejemplo la exportada desde GEE con CHIRPS, esa asignación tiene prioridad.
CARIBE = {"08", "13", "20", "23", "44", "47", "70", "88"}
ORINOQUIA = {"50", "81", "85", "99"}
AMAZONIA = {"18", "86", "91", "94", "95", "97"}
URABA = {"05837", "05490", "05051", "05659", "05045", "05147", "05172", "05665", "05480"}
PACIFICO_LITORAL = {"76109", "19318", "19418", "19809", "52835", "52079", "52250", "52390",
                    "52427", "52473", "52490", "52520", "52621", "52696"}
def region_default(k):
    d = k[:2]
    if k in URABA or d in CARIBE: return "Caribe"
    if d == "27" or k in PACIFICO_LITORAL: return "Pacífica"
    if d in ORINOQUIA: return "Orinoquía"
    if d in AMAZONIA: return "Amazonía"
    return "Andina"
REG_CSV = os.path.join(IN, "regiones_pluviometricas.csv")
override = {}
if os.path.exists(REG_CSV):
    rc = pd.read_csv(REG_CSV, dtype=str, sep=None, engine="python")
    def lab(v):
        v = str(v).strip()
        return f"Región {int(float(v)) + 1}" if v.replace(".", "", 1).isdigit() else v
    override = {str(c).strip().split(".")[0].zfill(5): lab(r) for c, r in zip(rc.iloc[:, 0], rc.iloc[:, 1])}
for f in mun:
    k = f["properties"]["k"]
    f["properties"]["r"] = override.get(k, region_default(k))
REG_FUENTE = ("Asignación municipal leída de regiones_pluviometricas.csv (regionalización CHIRPS)."
              if override else
              "Aproximación municipal por regiones naturales y régimen de lluvias (IDEAM): Caribe incluye Urabá; "
              "Pacífica incluye Chocó y el litoral de Valle, Cauca y Nariño; Orinoquía: Meta, Arauca, Casanare y Vichada; "
              "Amazonía: Caquetá, Putumayo, Guaviare, Guainía, Vaupés y Amazonas; el resto, Andina.")

# --- ONI oficial de NOAA CPC (ERSSTv6), descargado en cada regeneración
# Fuente principal: la tabla oficial de la página "Cold & Warm Episodes by Season" (un decimal, tal como
# la publica NOAA). Respaldo: el archivo de texto con dos decimales, redondeado a uno; puede diferir en
# ±0,1 en algunos meses porque NOAA redondea desde valores más precisos. El navegador no puede leer
# ninguna de las dos fuentes (NOAA no envía cabeceras CORS), por eso el ONI se incrusta aquí. Sin
# conexión se usa el último ONI guardado en oni_noaa.csv y, si tampoco existe, el ONI0 de la plantilla.
ONI_PAGINA = "https://www.cpc.ncep.noaa.gov/products/analysis_monitoring/enso/oni/v6/"
ONI_URL = "https://www.cpc.ncep.noaa.gov/data/indices/oni.ascii.txt"
ONI_CACHE = os.path.join(IN, "oni_noaa.csv")
SEAS = ["DJF", "JFM", "FMA", "MAM", "AMJ", "MJJ", "JJA", "JAS", "ASO", "SON", "OND", "NDJ"]
ANIO_ONI0 = 2020

def _descargar(url):
    with urllib.request.urlopen(url, timeout=30) as r:
        return r.read().decode("utf-8", "replace"), r.headers.get("Last-Modified", "")

def _oni_pagina():
    import html, re
    txt = html.unescape(re.sub(r"<[^>]+>", " ", _descargar(ONI_PAGINA)[0]))
    filas = []
    for m in re.finditer(r"\b(19[5-9]\d|20\d\d)((?:\s+-?\d+\.\d){1,12})(?=\s|$)", txt):
        for mes, v in enumerate(m.group(2).split(), 1):
            filas.append((int(m.group(1)), mes, float(v)))
    oni = pd.DataFrame(filas, columns=["anio", "mes", "oni"]).drop_duplicates(["anio", "mes"], keep="last")
    anios = sorted(oni.anio.unique())
    if len(anios) < 70 or anios != list(range(anios[0], anios[-1] + 1)):
        raise ValueError("la tabla de la página no tiene el formato esperado")
    return oni, f"NOAA CPC, ONI ERSSTv6, tabla oficial ({ONI_PAGINA})"

def _oni_texto():
    txt, publicado = _descargar(ONI_URL)
    filas = []
    for linea in txt.splitlines():
        p = linea.split()
        if len(p) == 4 and p[0] in SEAS and p[1].isdigit():
            o = float(p[3])
            filas.append((int(p[1]), SEAS.index(p[0]) + 1, float(np.sign(o) * np.floor(abs(o) * 10 + 0.5) / 10)))
    if not filas:
        raise ValueError("formato inesperado del archivo de texto")
    return (pd.DataFrame(filas, columns=["anio", "mes", "oni"]),
            f"NOAA CPC, ONI ERSSTv6, archivo de texto redondeado a un decimal ({ONI_URL}; publicado {publicado})")

def obtener_oni():
    try:
        try:
            oni, fuente = _oni_pagina()
        except Exception as e1:
            print(f"Aviso: no se pudo leer la tabla ONI de la página ({e1}); se usa el archivo de texto.")
            oni, fuente = _oni_texto()
        oni.to_csv(ONI_CACHE, index=False)
        fuente += f"; descargado el {datetime.date.today():%Y-%m-%d}"
    except Exception as e:
        if not os.path.exists(ONI_CACHE):
            print(f"Aviso: no se pudo descargar el ONI ({e}); el visor usará el ONI0 de la plantilla.")
            return None, None
        print(f"Aviso: no se pudo descargar el ONI ({e}); se usa {os.path.basename(ONI_CACHE)}.")
        oni = pd.read_csv(ONI_CACHE)
        fuente = f"NOAA CPC, ONI ERSSTv6; copia local {os.path.basename(ONI_CACHE)} " \
                 f"del {datetime.date.fromtimestamp(os.path.getmtime(ONI_CACHE)):%Y-%m-%d}"
    oni = oni[oni.anio >= ANIO_ONI0]
    tabla = {}
    for a, g in oni.groupby("anio"):
        v = [None] * 12
        for m, o in zip(g.mes, g.oni):
            v[m - 1] = round(float(o), 1) + 0.0   # + 0.0 evita -0.0
        tabla[str(a)] = v
    return tabla, fuente

ONI_TABLA, ONI_FUENTE = obtener_oni()

idx = {f["properties"]["k"]: i for i, f in enumerate(mun)}
df["m"] = df.cod_muni.apply(lambda v: idx.get(str(int(v)).zfill(5), -1) if pd.notna(v) else -1)

g = (df.groupby(["m", "y", "mo", "c", "s", "x"])
       .agg(n=("id", "size"), a=("a", "sum")).reset_index())
cube = {k: g[k].astype(int).tolist() for k in ["m", "y", "mo", "c", "s", "x", "n"]}
cube["a"] = g["a"].round(0).astype(int).tolist()

meta = {
    "fecha_min": str(t.min())[:10], "fecha_max": str(t.max())[:10],
    "eventos": int(len(df)), "sin_municipio": int((df.m < 0).sum()),
    "area_cap_ha": round(float(cap), 1),
    "regiones": REG_FUENTE, "no_veg": sorted(NO_VEG), "conf": CONF,
}
if ONI_TABLA:
    meta["oni"], meta["oni_fuente"] = ONI_TABLA, ONI_FUENTE
json.dump({"meta": meta, "cube": cube, "mun": mun, "dep": dep},
          open(OUT, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
# --- Insertar los datos en la plantilla y escribir el visor final
tpl = open(TEMPLATE, encoding="utf-8").read()
assert "__DATA__" in tpl, "La plantilla no contiene el marcador __DATA__"
data_txt = open(OUT, encoding="utf-8").read().replace("</", "<\\/")
visor = tpl.replace("__DATA__", data_txt)
open(OUT_HTML, "w", encoding="utf-8").write(visor)
# --- Versión en línea: igual al visor, pero carga D3 desde cdnjs (con SRI) en lugar de incrustarlo.
# Es la que se publica en GitHub Pages (index.html redirige a ella).
import re
D3_CDN = ('<script src="https://cdnjs.cloudflare.com/ajax/libs/d3/7.8.5/d3.min.js" '
          'integrity="sha512-M7nHCiNUOwFt6Us3r8alutZLm9qMt4s9951uo8jqO4UwJ1hziseL6O3ndFyigx6+LREfZqnhHxYjKRJ8ZQ69DQ==" '
          'crossorigin="anonymous" referrerpolicy="no-referrer"></script>')
d3_incrustado = re.compile(r"<script>\s*// https://d3js\.org v7\.8\.5.*?</script>", re.S)
assert len(d3_incrustado.findall(visor)) == 1, "La plantilla debe tener exactamente un bloque de D3 incrustado"
OUT_ONLINE = os.path.join(os.path.dirname(os.path.abspath(OUT_HTML)), "visor_linea_base_incendios_online.html")
open(OUT_ONLINE, "w", encoding="utf-8", newline="\n").write(d3_incrustado.sub(lambda m: D3_CDN, visor, count=1))
print("Eventos:", meta["eventos"], "| filas del cubo:", len(g))
if ONI_TABLA:
    ult = max((int(a), m) for a, v in ONI_TABLA.items() for m, o in enumerate(v) if o is not None)
    print(f"ONI: {ONI_FUENTE} | último mes con dato: {ult[0]}-{ult[1] + 1:02d}")
print("Visor generado:", OUT_HTML, f"({os.path.getsize(OUT_HTML)/1e6:.1f} MB)")
print("Versión en línea:", OUT_ONLINE, f"({os.path.getsize(OUT_ONLINE)/1e6:.1f} MB)")
