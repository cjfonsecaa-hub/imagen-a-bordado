// Ejecuta el motor de bordado (Python) dentro del navegador con Pyodide.
// Corre en un Web Worker para que la pagina no se congele mientras procesa.

const params = new URL(self.location.href).searchParams;
const PYODIDE_URL = params.get("pyodide") || "https://cdn.jsdelivr.net/pyodide/v0.29.5/full/";
const BASE = new URL(".", self.location.href).href;

importScripts(PYODIDE_URL + "pyodide.js");

const estado = (texto) => self.postMessage({ tipo: "estado", texto });

async function iniciar() {
  estado("Descargando Python (solo la primera vez)…");
  const py = await loadPyodide({ indexURL: PYODIDE_URL });
  estado("Cargando OpenCV y librerías de geometría…");
  await py.loadPackage(["numpy", "opencv-python", "shapely", "micropip"]);
  const micropip = py.pyimport("micropip");
  await micropip.install(BASE + "pyembroidery-1.5.1-py2.py3-none-any.whl");
  const codigo = await (await fetch(BASE + "imagen_a_bordado.py", { cache: "no-cache" })).text();
  py.FS.writeFile("/home/pyodide/imagen_a_bordado.py", codigo);
  py.runPython(`
import sys, json
sys.path.insert(0, "/home/pyodide")
import imagen_a_bordado as motor

def convertir(datos, opciones_json):
    o = json.loads(opciones_json)
    try:
        r = motor.procesar(bytes(datos), **o)
    except ValueError as e:
        return {"error": str(e)}
    return {"stats": json.dumps(r["stats"]), "vista_previa": r["vista_previa"], "archivos": r["archivos"]}
`);
  return py;
}

const listo = iniciar().then(
  (py) => { self.postMessage({ tipo: "listo" }); return py; },
  (err) => { self.postMessage({ tipo: "fallo_carga", texto: String(err) }); throw err; }
);

self.onmessage = async (ev) => {
  const { id, imagen, opciones } = ev.data;
  try {
    const py = await listo;
    const convertir = py.globals.get("convertir");
    const t0 = performance.now();
    const res = convertir(new Uint8Array(imagen), JSON.stringify(opciones));
    const r = res.toJs({ dict_converter: Object.fromEntries });
    res.destroy();
    convertir.destroy();
    if (r.error) throw new Error(r.error);
    const archivos = {};
    const transferir = [];
    for (const [fmt, datos] of Object.entries(r.archivos)) {
      archivos[fmt] = datos;
      transferir.push(datos.buffer);
    }
    transferir.push(r.vista_previa.buffer);
    self.postMessage({
      tipo: "resultado", id,
      stats: JSON.parse(r.stats),
      vista_previa: r.vista_previa,
      archivos,
      segundos: (performance.now() - t0) / 1000,
    }, transferir);
  } catch (err) {
    self.postMessage({ tipo: "error", id, texto: err.message || String(err) });
  }
};
