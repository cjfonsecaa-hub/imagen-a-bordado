"""
App web: convierte imagenes JPG/PNG en archivos de bordado (PES, DST, JEF...).

Version con servidor (alternativa a GitHub Pages). Desde la raiz del repositorio:
Local:   uvicorn servidor.app:app --reload   ->  http://localhost:8000
Render:  ver render.yaml
"""
import base64
import os
import re
import sys
import threading

# El motor vive en la raiz del repositorio (lo comparte con la version de GitHub Pages)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse

import imagen_a_bordado as motor

MAX_MB = 15
BASE = os.path.dirname(os.path.abspath(__file__))

app = FastAPI(title="Imagen a bordado")
# Un proceso a la vez: el plan gratuito de Render tiene poca RAM y CPU
_cerrojo = threading.Semaphore(1)


@app.get("/")
def inicio():
    return FileResponse(os.path.join(BASE, "static", "index.html"))


@app.get("/health")
def health():
    return {"ok": True}


def _nombre_base(nombre):
    base = os.path.splitext(os.path.basename(nombre or "diseno"))[0]
    base = re.sub(r"[^A-Za-z0-9 _.-]", "", base).strip() or "diseno"
    return base[:60]


@app.post("/api/convertir")
def convertir(
    imagen: UploadFile = File(...),
    aro: str = Form("100x100"),
    ajustar_aro: bool = Form(True),
    ancho: float = Form(90),
    colores: int = Form(6),
    suavizado: float = Form(0.0),
    area_min: float = Form(3.0),
    densidad: float = Form(0.42),
    largo: float = Form(3.0),
    angulo: float = Form(45),
    compensacion: float = Form(0.15),
    con_fondo: bool = Form(False),
    formatos: str = Form("pes,dst"),
):
    datos = imagen.file.read(MAX_MB * 1024 * 1024 + 1)
    if len(datos) > MAX_MB * 1024 * 1024:
        raise HTTPException(413, f"La imagen supera {MAX_MB} MB.")
    try:
        aro_mm = tuple(float(v) for v in aro.lower().split("x"))
        assert len(aro_mm) == 2 and all(20 <= v <= 500 for v in aro_mm)
    except Exception:
        raise HTTPException(400, "Tamano de aro invalido. Usa el formato 100x100.")
    fmts = [f.strip().lower() for f in formatos.split(",") if f.strip().lower() in motor.ESCRITORES]
    if not fmts:
        fmts = ["pes"]

    # Limites razonables para que el servidor no se sature
    ancho = min(max(ancho, 10), 400)
    colores = min(max(colores, 2), 16)
    densidad = min(max(densidad, 0.25), 1.5)
    largo = min(max(largo, 1.5), 7.0)

    if not _cerrojo.acquire(timeout=120):
        raise HTTPException(503, "El servidor esta ocupado. Intenta de nuevo en un momento.")
    try:
        r = motor.procesar(datos, ancho=ancho, colores=colores, densidad=densidad, largo=largo,
                           angulo=angulo, area_min=area_min, suavizado=suavizado,
                           compensacion=compensacion, con_fondo=con_fondo, aro=aro_mm,
                           ajustar_aro=ajustar_aro, formatos=fmts)
    except ValueError as e:
        raise HTTPException(400, str(e))
    finally:
        _cerrojo.release()

    return JSONResponse({
        "nombre": _nombre_base(imagen.filename),
        "stats": r["stats"],
        "vista_previa": base64.b64encode(r["vista_previa"]).decode(),
        "archivos": {fmt: base64.b64encode(b).decode() for fmt, b in r["archivos"].items()},
    })
