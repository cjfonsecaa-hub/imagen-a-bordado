# Brendaguja

De imagen a bordado.

Convierte imágenes JPG o PNG en archivos de bordado (PES para Brother, DST, JEF, EXP, VP3).
Subes la imagen, ves la vista previa de las puntadas y descargas el archivo.

Corre completo en el navegador con [Pyodide](https://pyodide.org) (Python compilado a WebAssembly),
así que se puede publicar gratis en GitHub Pages, sin servidor.

## Estructura

| Archivo | Para qué |
|---|---|
| `index.html` | Interfaz |
| `worker.js` | Carga Pyodide y ejecuta el motor en segundo plano |
| `imagen_a_bordado.py` | Motor de conversión (el mismo para navegador, servidor y línea de comandos) |
| `pyembroidery-1.5.1-…whl` | Librería que escribe PES/DST, incluida para no depender de PyPI |
| `.nojekyll` | Le dice a GitHub Pages que publique los archivos tal cual |
| `servidor/`, `render.yaml` | Versión alternativa con FastAPI para Render |

## Publicar en GitHub Pages

```powershell
git init
git add index.html worker.js imagen_a_bordado.py pyembroidery-1.5.1-py2.py3-none-any.whl .nojekyll README.md .gitignore render.yaml servidor/app.py servidor/requirements.txt servidor/static/index.html
git commit -m "feat: add in-browser image to embroidery converter"
git branch -M main
git remote add origin https://github.com/Javfonseca/imagen-a-bordado.git
git push -u origin main
```

En GitHub: Settings > Pages > Source: "Deploy from a branch" > Branch: `main`, carpeta `/ (root)` > Save.
En uno o dos minutos queda en `https://javfonseca.github.io/imagen-a-bordado/`.

Nota: en cuentas gratuitas, GitHub Pages requiere que el repositorio sea público.
El código queda visible, pero las imágenes que subas nunca salen de tu equipo.

## Probar en tu PC antes de publicar

Abrir `index.html` con doble clic no funciona (el navegador bloquea el worker). Sirve la carpeta:

```powershell
python -m http.server 8000
```

Abre http://localhost:8000

## Si algo falla: plan B en Render

```powershell
python -m venv venv
.\venv\Scripts\activate
pip install -r servidor/requirements.txt
uvicorn servidor.app:app --reload
```

Para publicar: en Render, New > Blueprint > elige este repositorio (usa `render.yaml`).

## Línea de comandos

```powershell
pip install pyembroidery opencv-python-headless shapely numpy
python imagen_a_bordado.py cuervo.png --ajustar-aro --aro 100x100 --colores 10 --suavizado 1.5 --area-min 8
```

## Ajustes por tipo de imagen

| Tipo | Suavizado | Área mínima | Colores |
|---|---|---|---|
| Logo o dibujo plano | 0 | 3 | 4 a 8 |
| Ilustración con textura | 1.5 | 8 | 8 a 12 |
| Fotografía | 1.2 | 8 | 6 a 10 |

## Limitaciones actuales

- Solo genera relleno tatami; aún no hay satén ni puntada corrida, así que líneas finas y detalles menores a ~0,6 mm se pierden.
- Densidad y compensación deben calibrarse con una prueba real en tela.
