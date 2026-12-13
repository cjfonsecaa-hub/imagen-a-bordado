#!/usr/bin/env python3
"""
imagen_a_bordado.py
Convierte una imagen JPG/PNG en archivos de bordado PES (Brother) y DST (Tajima).

Flujo:
  1. Carga la imagen y la escala al ancho deseado en mm.
  2. Reduce la imagen a N colores (k-means en espacio Lab).
  3. Detecta y descarta el fondo (transparencia o color dominante del borde).
  4. Convierte cada color en poligonos (con huecos).
  5. Genera puntadas: underlay + relleno tatami escalonado.
  6. Ordena colores y formas, agrega remates (lock stitches) y cortes.
  7. Exporta PES / DST y una vista previa PNG de las puntadas.

Uso:
  python imagen_a_bordado.py logo.png --ancho 90 --colores 5
"""
import argparse
import io
import math
import os
import sys

import cv2
import numpy as np
import pyembroidery as pe
from shapely import affinity
from shapely.geometry import LineString, MultiPolygon, Polygon
from shapely.validation import make_valid

PX_PER_MM = 10  # resolucion de trabajo: 1 px = 0.1 mm (misma unidad de pyembroidery)


# ---------------------------------------------------------------- imagen
def decodificar(fuente):
    """fuente: ruta de archivo o bytes de la imagen."""
    if isinstance(fuente, (bytes, bytearray)):
        img = cv2.imdecode(np.frombuffer(fuente, np.uint8), cv2.IMREAD_UNCHANGED)
    else:
        img = cv2.imread(fuente, cv2.IMREAD_UNCHANGED)
    if img is None:
        raise ValueError("No se pudo leer la imagen. Usa un archivo JPG o PNG.")
    return img


def cargar_imagen(fuente, ancho_mm):
    img = decodificar(fuente) if not isinstance(fuente, np.ndarray) else fuente
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    transparente = None
    if img.shape[2] == 4:
        transparente = img[:, :, 3] < 128
        img = img[:, :, :3].copy()
        img[transparente] = 255
    h, w = img.shape[:2]
    escala = ancho_mm * PX_PER_MM / w
    nuevo = (max(1, round(w * escala)), max(1, round(h * escala)))
    interp = cv2.INTER_AREA if escala < 1 else cv2.INTER_CUBIC
    img = cv2.resize(img, nuevo, interpolation=interp)
    if transparente is not None:
        transparente = cv2.resize(transparente.astype(np.uint8), nuevo,
                                  interpolation=cv2.INTER_NEAREST).astype(bool)
    return img, transparente


def suavizar(img, nivel_mm):
    """Elimina textura (ruido JPEG, sombreado de hilo, grano de foto) conservando bordes."""
    if nivel_mm <= 0:
        return cv2.bilateralFilter(img, 9, 40, 40)
    k = max(3, int(nivel_mm * PX_PER_MM) | 1)
    img = cv2.medianBlur(img, k)
    img = cv2.pyrMeanShiftFiltering(img, sp=int(k * 1.5), sr=28)
    return cv2.bilateralFilter(img, 9, 40, 40)


def absorber_fragmentos(etiquetas, area_min_px):
    """Las zonas demasiado pequenas para bordar se asignan al color vecino (sin dejar huecos)."""
    sin_asignar = np.zeros(etiquetas.shape, bool)
    for k in np.unique(etiquetas):
        if k < 0:
            continue
        n, comp, stats, _ = cv2.connectedComponentsWithStats((etiquetas == k).astype(np.uint8), connectivity=4)
        pequenas = np.where(stats[:, cv2.CC_STAT_AREA] < area_min_px)[0]
        pequenas = pequenas[pequenas > 0]
        if len(pequenas):
            sin_asignar |= np.isin(comp, pequenas)
    if not sin_asignar.any():
        return etiquetas
    _, idx = cv2.distanceTransformWithLabels(sin_asignar.astype(np.uint8), cv2.DIST_L2, 3,
                                             labelType=cv2.DIST_LABEL_PIXEL)
    ys, xs = np.where(~sin_asignar)
    mapa = np.zeros(idx.max() + 1, np.int32)
    mapa[idx[ys, xs]] = etiquetas[ys, xs]
    salida = etiquetas.copy()
    salida[sin_asignar] = mapa[idx[sin_asignar]]
    return salida


def cuantizar(img, n_colores, transparente):
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    pix = lab.reshape(-1, 3).astype(np.float32)
    validos = pix if transparente is None else pix[~transparente.reshape(-1)]
    rng = np.random.default_rng(0)
    muestra = validos[rng.choice(len(validos), min(60000, len(validos)), replace=False)]
    cv2.setRNGSeed(0)  # resultado repetible: misma imagen, mismo bordado
    crit = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 50, 0.5)
    _, _, centros = cv2.kmeans(muestra, n_colores, None, crit, 4, cv2.KMEANS_PP_CENTERS)
    # Asigna cada pixel al centro mas cercano
    d = ((pix[:, None, :] - centros[None, :, :]) ** 2).sum(axis=2)
    etiquetas = d.argmin(axis=1).reshape(img.shape[:2]).astype(np.int32)
    # Suavizado por mayoria: elimina pixeles sueltos y bordes dentados
    votos = np.stack([cv2.blur((etiquetas == k).astype(np.uint8) * 255, (9, 9))
                      for k in range(n_colores)])
    etiquetas = votos.argmax(axis=0).astype(np.int32)
    if transparente is not None:
        etiquetas[transparente] = -1
    centros_bgr = cv2.cvtColor(centros.reshape(1, -1, 3).astype(np.uint8),
                               cv2.COLOR_LAB2BGR).reshape(-1, 3)
    return etiquetas, centros_bgr


def detectar_fondo(etiquetas):
    borde = np.concatenate([etiquetas[0], etiquetas[-1], etiquetas[:, 0], etiquetas[:, -1]])
    borde = borde[borde >= 0]
    if len(borde) == 0:
        return None
    vals, cuentas = np.unique(borde, return_counts=True)
    i = cuentas.argmax()
    return int(vals[i]) if cuentas[i] / len(borde) > 0.6 else None


# ------------------------------------------------------------- geometria
def poligonos(geom):
    """Aplana cualquier geometria (Multi, colecciones anidadas) a una lista de Polygon."""
    if geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom]
    if hasattr(geom, "geoms"):
        return [p for g in geom.geoms for p in poligonos(g)]
    return []


def mascara_a_poligonos(mascara, area_min_mm2):
    contornos, jer = cv2.findContours(mascara, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if jer is None:
        return []
    jer = jer[0]
    polis = []
    for i, c in enumerate(contornos):
        if jer[i][3] != -1 or len(c) < 3:
            continue  # solo contornos exteriores; los huecos se agregan abajo
        exterior = c.reshape(-1, 2) / PX_PER_MM
        huecos = []
        j = jer[i][2]
        while j != -1:
            if len(contornos[j]) >= 3:
                huecos.append(contornos[j].reshape(-1, 2) / PX_PER_MM)
            j = jer[j][0]
        p = make_valid(make_valid(Polygon(exterior, huecos)).simplify(0.08))
        polis += [q for q in poligonos(p) if q.area >= area_min_mm2]
    return polis


def segmentos_de_fila(geom, y, xmin, xmax):
    inter = geom.intersection(LineString([(xmin - 1, y), (xmax + 1, y)]))
    segs = []
    for g in getattr(inter, "geoms", [inter]):
        if isinstance(g, LineString) and g.length > 0.3:
            xs = [p[0] for p in g.coords]
            segs.append((min(xs), max(xs)))
    return sorted(segs)


def relleno_tatami(poly, angulo, espaciado, largo, desfase_filas=3):
    """Devuelve una lista de cadenas; cada cadena es una lista de puntos (mm) continua."""
    if poly.is_empty:
        return []
    centro = poly.centroid
    rp = affinity.rotate(poly, -angulo, origin=centro)
    xmin, ymin, xmax, ymax = rp.bounds
    filas = []
    y = ymin + espaciado / 2
    while y < ymax:
        filas.append((y, segmentos_de_fila(rp, y, xmin, xmax)))
        y += espaciado

    # Agrupa segmentos en "columnas" continuas (zonas que se pueden coser sin saltar).
    # Solo se unen dos filas si el traslado entre ellas queda dentro de la forma.
    zona = rp.buffer(0.15)
    usados = [[False] * len(s) for _, s in filas]
    grupos = []
    for fi in range(len(filas)):
        for si in range(len(filas[fi][1])):
            if usados[fi][si]:
                continue
            usados[fi][si] = True
            grupo = [(fi, si)]
            actual, f = filas[fi][1][si], fi
            while f + 1 < len(filas):
                sig = None
                lado = 1 if len(grupo) % 2 == 1 else 0  # fila actual termina a la derecha o izquierda
                for sj, s in enumerate(filas[f + 1][1]):
                    if not usados[f + 1][sj] and s[0] < actual[1] - 0.2 and s[1] > actual[0] + 0.2:
                        traslado = LineString([(actual[lado], filas[f][0]), (s[lado], filas[f + 1][0])])
                        if zona.contains(traslado):
                            sig = sj
                        break
                if sig is None:
                    break
                f += 1
                usados[f][sig] = True
                grupo.append((f, sig))
                actual = filas[f][1][sig]
            grupos.append(grupo)

    cadenas = []
    for grupo in grupos:
        pts = []
        for k, (fi, si) in enumerate(grupo):
            y = filas[fi][0]
            x0, x1 = filas[fi][1][si]
            # Patron tatami: cada fila desplaza las penetraciones 1/3 del largo
            off = (fi % desfase_filas) * largo / desfase_filas
            interiores = [x for x in np.arange(math.floor((x0 - off) / largo) * largo + off, x1, largo)
                          if x0 + 0.5 < x < x1 - 0.5]
            fila = [x0] + interiores + [x1]
            if k % 2 == 1:
                fila = fila[::-1]
            pts.extend((x, y) for x in fila)
        # Regresa a la orientacion original
        ang = math.radians(angulo)
        ca, sa = math.cos(ang), math.sin(ang)
        cx, cy = centro.x, centro.y
        pts = [(cx + (x - cx) * ca - (y - cy) * sa, cy + (x - cx) * sa + (y - cy) * ca)
               for x, y in pts]
        cadenas.append(pts)
    return cadenas


def _tramo(anillo, t0, t1):
    from shapely.ops import substring
    L = anillo.length
    if 0 <= t1 <= L and 0 <= t0 <= L:
        return list(substring(anillo, t0, t1).coords)
    if t1 > L:
        return list(substring(anillo, t0, L).coords) + list(substring(anillo, 0, t1 - L).coords)
    return list(substring(anillo, t0, 0).coords) + list(substring(anillo, L, L + t1).coords)


def camino_por_borde(poly, a, b, paso=2.0, largo_max=30.0):
    """Ruta de traslado caminando por el borde interno de la forma, de a hasta b."""
    from shapely.geometry import Point
    pa, pb = Point(a), Point(b)
    for parte in poligonos(poly.buffer(-0.25)):
        for anillo in [parte.exterior] + list(parte.interiors):
            if anillo.distance(pa) > 0.8 or anillo.distance(pb) > 0.8:
                continue
            L = anillo.length
            ta, tb = anillo.project(pa), anillo.project(pb)
            adelante, atras = (tb - ta) % L, (ta - tb) % L
            d = min(adelante, atras)
            if d > largo_max:
                return None
            signo = 1 if adelante <= atras else -1
            n = max(1, math.ceil(d / paso))
            pts = []
            for k in range(1, n + 1):
                t = (ta + signo * d * k / n) % L
                q = anillo.interpolate(t)
                pts.append((q.x, q.y))
            return pts
    return None


def ordenar_cercano(items, punto, inicio_de, fin_de):
    """Ordena por vecino mas cercano para reducir saltos."""
    restantes = list(items)
    orden = []
    while restantes:
        i = min(range(len(restantes)), key=lambda k: math.dist(punto, inicio_de(restantes[k])))
        it = restantes.pop(i)
        orden.append(it)
        punto = fin_de(it)
    return orden, punto


# ------------------------------------------------------------- puntadas
class Constructor:
    def __init__(self, salto_max=2.5, puntada_max=7.0):
        self.patron = pe.EmbPattern()
        self.pos = None
        self.salto_max = salto_max
        self.puntada_max = puntada_max
        self.n_colores = 0

    def _stitch(self, p):
        if self.pos is not None and math.dist(self.pos, p) < 0.05:
            return  # evita puntadas de largo cero (dos golpes en el mismo agujero)
        self.patron.add_stitch_absolute(pe.STITCH, p[0] * 10, p[1] * 10)
        self.pos = p

    def nuevo_color(self, bgr):
        hilo = pe.EmbThread()
        hilo.set_color(int(bgr[2]), int(bgr[1]), int(bgr[0]))
        self.patron.add_thread(hilo)
        if self.n_colores > 0:
            self.patron.add_command(pe.COLOR_CHANGE)
            self.pos = None
        self.n_colores += 1

    def remate(self, p, hacia):
        # 3 puntadas pequenas de ida y vuelta para asegurar el hilo
        dx, dy = hacia[0] - p[0], hacia[1] - p[1]
        n = math.hypot(dx, dy) or 1
        q = (p[0] + dx / n * 0.4, p[1] + dy / n * 0.4)
        for r in (p, q, p, q, p):
            self._stitch(r)

    def coser(self, puntos, forma=None):
        if len(puntos) < 2:
            return
        inicio = puntos[0]
        ruta = None
        if self.pos is not None and forma is not None and math.dist(self.pos, inicio) > 0.5:
            if forma.buffer(0.1).contains(LineString([self.pos, inicio])):
                ruta = [self.pos]
            else:
                borde = camino_por_borde(forma, self.pos, inicio)
                if borde:
                    ruta = [self.pos] + borde
        if ruta:
            puntos = ruta + list(puntos)  # viaja cosiendo por dentro de la forma, sin cortar
        elif self.pos is None or math.dist(self.pos, inicio) > self.salto_max:
            if self.pos is not None:
                self.remate(self.pos, self._previo)
                self.patron.add_command(pe.TRIM)
            self.patron.add_stitch_absolute(pe.JUMP, inicio[0] * 10, inicio[1] * 10)
            self.pos = inicio
            self.remate(inicio, puntos[1])
        for p in puntos[1:]:
            # Divide puntadas demasiado largas
            d = math.dist(self.pos, p)
            if d > self.puntada_max:
                n = math.ceil(d / self.puntada_max)
                a = self.pos
                for k in range(1, n):
                    self._stitch((a[0] + (p[0] - a[0]) * k / n, a[1] + (p[1] - a[1]) * k / n))
            self._previo = self.pos
            self._stitch(p)

    def terminar(self):
        if self.pos is not None:
            self.remate(self.pos, self._previo)
            self.patron.add_command(pe.TRIM)
        self.patron.add_command(pe.END)


def vista_previa(patron, ruta=None, escala=8):
    xmin, ymin, xmax, ymax = patron.bounds()
    m = 40
    w = int((xmax - xmin) / 10 * escala) + 2 * m
    h = int((ymax - ymin) / 10 * escala) + 2 * m
    lienzo = np.full((h, w, 3), 250, np.uint8)
    hilos = patron.threadlist
    ci = 0
    prev = None
    for x, y, cmd in patron.stitches:
        c = cmd & pe.COMMAND_MASK
        p = (int((x - xmin) / 10 * escala) + m, int((y - ymin) / 10 * escala) + m)
        if c == pe.STITCH:
            if prev is not None:
                t = hilos[min(ci, len(hilos) - 1)]
                col = (t.get_blue(), t.get_green(), t.get_red())
                cv2.line(lienzo, prev, p, (60, 60, 60), 3, cv2.LINE_AA)  # sombra del hilo
                cv2.line(lienzo, prev, p, col, 2, cv2.LINE_AA)
            prev = p
        elif c == pe.COLOR_CHANGE:
            ci += 1
            prev = None
        elif c in (pe.JUMP, pe.TRIM):
            prev = None if c == pe.TRIM else p
    ok, png = cv2.imencode(".png", lienzo)
    if ruta:
        with open(ruta, "wb") as f:
            f.write(png.tobytes())
    return png.tobytes()


# ---------------------------------------------------------------- motor
ESCRITORES = {"pes": pe.write_pes, "dst": pe.write_dst, "jef": pe.write_jef,
              "exp": pe.write_exp, "vp3": pe.write_vp3}


def recortar_margenes(img):
    """Quita los margenes transparentes para que el tamano corresponda al dibujo real."""
    if img.ndim == 3 and img.shape[2] == 4:
        ys, xs = np.where(img[:, :, 3] >= 128)
        if len(xs):
            return img[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    return img


def ancho_para_aro(img, aro, margen=4.0):
    """Ancho maximo (mm) para que el diseno quepa en el aro, conservando proporcion."""
    h, w = img.shape[:2]
    aw, ah = aro
    return round(min(aw - margen, (ah - margen) * w / h), 1)


def procesar(fuente, ancho=90, colores=5, densidad=0.42, largo=3.0, angulo=45,
             area_min=3.0, suavizado=0.0, compensacion=0.15, con_fondo=False,
             aro=(100, 100), ajustar_aro=False, formatos=("pes", "dst")):
    """Convierte una imagen (ruta o bytes) en archivos de bordado.
    Devuelve dict con: archivos {fmt: bytes}, vista_previa (PNG bytes) y estadisticas."""
    original = recortar_margenes(decodificar(fuente))
    if ajustar_aro:
        ancho = ancho_para_aro(original, aro)
    img, transp = cargar_imagen(original, ancho)
    img = suavizar(img, suavizado)
    etiquetas, paleta = cuantizar(img, colores, transp)
    etiquetas = absorber_fragmentos(etiquetas, int(area_min * PX_PER_MM ** 2))
    if transp is not None:
        etiquetas[transp] = -1
    fondo = None if (con_fondo or transp is not None) else detectar_fondo(etiquetas)

    capas = []
    for k in range(len(paleta)):
        if k == fondo:
            continue
        mascara = (etiquetas == k).astype(np.uint8) * 255
        polis = mascara_a_poligonos(mascara, area_min / 2)
        if polis:
            capas.append((paleta[k], polis, sum(p.area for p in polis)))
    if not capas:
        raise ValueError("No se encontraron zonas para bordar. Prueba con mas colores o con 'bordar fondo'.")
    capas.sort(key=lambda c: -c[2])  # colores grandes primero, detalles encima al final

    alto_mm = img.shape[0] / PX_PER_MM
    cx, cy = ancho / 2, alto_mm / 2  # centra el diseno en el origen

    cons = Constructor()
    pos = (0.0, 0.0)
    for i, (color, polis, _) in enumerate(capas):
        cons.nuevo_color(color)
        ang_top = angulo + (i % 2) * 90  # alterna angulo entre colores para dar textura
        polis = [affinity.translate(p, -cx, -cy) for p in polis]
        polis, pos = ordenar_cercano(polis, pos,
                                     lambda p: p.exterior.coords[0], lambda p: p.centroid.coords[0])
        for p in polis:
            bloques = []
            # Underlay: relleno abierto perpendicular sobre la forma reducida
            for g in poligonos(p.buffer(-0.4)):
                if g.area > 2:
                    bloques += relleno_tatami(g, ang_top + 90, 1.8, 3.0)
            n_ul = len(bloques)
            # Relleno principal con compensacion de tiron
            for g in poligonos(make_valid(p.buffer(compensacion))):
                bloques += relleno_tatami(g, ang_top, densidad, largo)
            pend = cons.pos or pos
            for grupo in (bloques[:n_ul], bloques[n_ul:]):
                grupo, pend = ordenar_cercano(grupo, pend, lambda c: c[0], lambda c: c[-1])
                for cadena in grupo:
                    cons.coser(cadena, p)
            if cons.pos:
                pos = cons.pos
    cons.terminar()

    patron = cons.patron
    archivos = {}
    for fmt in formatos:
        buf = io.BytesIO()
        ESCRITORES[fmt](patron, buf)
        archivos[fmt] = buf.getvalue()

    xmin, ymin, xmax, ymax = patron.bounds()
    w_mm, h_mm = (xmax - xmin) / 10, (ymax - ymin) / 10
    n_punt = patron.count_stitch_commands(pe.STITCH)
    aw, ah = aro
    stats = {
        "ancho_mm": round(w_mm, 1), "alto_mm": round(h_mm, 1),
        "puntadas": n_punt, "colores": len(capas),
        "cortes": patron.count_stitch_commands(pe.TRIM),
        "minutos": round(n_punt / 650),
        "cabe_en_aro": (w_mm <= aw and h_mm <= ah) or (w_mm <= ah and h_mm <= aw),
        "aro": f"{aw:g}x{ah:g}",
        "hilos": ["#%02x%02x%02x" % (int(c[2]), int(c[1]), int(c[0])) for c, _, _ in capas],
    }
    return {"archivos": archivos, "vista_previa": vista_previa(patron), "stats": stats}


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description="Convierte JPG/PNG en archivos de bordado PES/DST.")
    ap.add_argument("imagen")
    ap.add_argument("--ancho", type=float, default=90, help="ancho del diseno en mm (def. 90)")
    ap.add_argument("--ajustar-aro", action="store_true", help="calcula el ancho maximo que cabe en el aro")
    ap.add_argument("--colores", type=int, default=5, help="numero de colores de la imagen, incluido el fondo (def. 5)")
    ap.add_argument("--densidad", type=float, default=0.42, help="separacion entre filas del relleno en mm (def. 0.42)")
    ap.add_argument("--largo", type=float, default=3.0, help="largo de puntada del relleno en mm (def. 3.0)")
    ap.add_argument("--angulo", type=float, default=45, help="angulo del relleno en grados (def. 45)")
    ap.add_argument("--area-min", type=float, default=3.0, help="zonas menores a esta area (mm2) se unen al color vecino (def. 3)")
    ap.add_argument("--suavizado", type=float, default=0.0,
                    help="mm de textura a eliminar; usa 0.8 a 1.5 para fotos o imagenes con textura de hilo (def. 0)")
    ap.add_argument("--compensacion", type=float, default=0.15, help="compensacion de tiron en mm (def. 0.15)")
    ap.add_argument("--con-fondo", action="store_true", help="borda tambien el color de fondo")
    ap.add_argument("--aro", default="100x100", help="tamano del aro en mm, ej. 100x100, 130x180")
    ap.add_argument("--formatos", default="pes,dst", help="formatos de salida: " + ",".join(ESCRITORES))
    ap.add_argument("--salida", default=None, help="nombre base de salida")
    a = ap.parse_args()

    base = a.salida or os.path.splitext(a.imagen)[0]
    aro = tuple(float(v) for v in a.aro.lower().split("x"))
    formatos = [f.strip().lower() for f in a.formatos.split(",") if f.strip()]
    try:
        r = procesar(a.imagen, ancho=a.ancho, colores=a.colores, densidad=a.densidad, largo=a.largo,
                     angulo=a.angulo, area_min=a.area_min, suavizado=a.suavizado,
                     compensacion=a.compensacion, con_fondo=a.con_fondo, aro=aro,
                     ajustar_aro=a.ajustar_aro, formatos=formatos)
    except ValueError as e:
        sys.exit(str(e))
    for fmt, datos in r["archivos"].items():
        with open(f"{base}.{fmt}", "wb") as f:
            f.write(datos)
        print(f"Archivo generado: {base}.{fmt}")
    with open(f"{base}_vista_previa.png", "wb") as f:
        f.write(r["vista_previa"])
    print(f"Vista previa:     {base}_vista_previa.png")
    st = r["stats"]
    print(f"Tamano: {st['ancho_mm']} x {st['alto_mm']} mm | Puntadas: {st['puntadas']} | "
          f"Colores: {st['colores']} | Cortes: {st['cortes']}")
    print(f"Tiempo estimado a 650 ppm: {st['minutos']} min")
    if not st["cabe_en_aro"]:
        print(f"ADVERTENCIA: el diseno no cabe en el aro {st['aro']} mm. Reduce --ancho o usa --ajustar-aro.")


if __name__ == "__main__":
    main()
