"""Enterarse de que publicaste una versión nueva.

CalSync no se cambia a sí mismo a escondidas. Mira una vez al día si hay una
release más nueva en GitHub y, si la hay, lo enseña arriba del dashboard.
Quien decide actualizar es siempre una persona, con un botón.

Aquí no se instala nada: eso lo hace `install.sh`, el mismo archivo con el que
se instaló CalSync la primera vez. Tener una sola copia de la lógica de
instalación es lo que evita que el camino de actualizar se desvíe del de
instalar y nadie se entere hasta que falla.
"""

import json
import re
import urllib.request

from . import __version__, config

# Dónde se publica. Si el repositorio se muda, estas tres líneas son lo único
# que hay que cambiar — y lo mismo arriba de install.sh.
REPO = "davidmercado-ruca/CalSync"
API_RELEASE = f"https://api.github.com/repos/{REPO}/releases/latest"
INSTALADOR = f"https://raw.githubusercontent.com/{REPO}/main/install.sh"


def instalada():
    """Qué versión está corriendo de verdad.

    El instalador escribe la etiqueta que bajó en un archivo al lado del
    código, y es ese archivo el que manda. Leerlo en vez de una constante del
    paquete evita el error silencioso que si no sería cuestión de tiempo:
    publicar `v1.3.0` y olvidar subir el número a mano dejaría a todo el equipo
    viendo para siempre un aviso de una actualización que ya aplicaron.

    Si el archivo no está —la copia de desarrollo, que corre desde la carpeta
    del repositorio y nunca se instala— vale la constante del paquete.
    """
    try:
        texto = (config.PROJECT_DIR / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return __version__
    return texto.lstrip("vV") or __version__


def numeros(version):
    """«v1.12.0» → (1, 12, 0). Lo que no sea cifra se ignora.

    Se comparan números y no texto a propósito: alfabéticamente «1.9» va
    después de «1.12», y esa comparación al revés es la que más veces se haría
    mal, porque las versiones de dos cifras son las que más se publican.
    """
    partes = re.findall(r"\d+", version or "")
    return tuple(int(p) for p in partes[:3]) or (0,)


def hay_novedad(instalada, publicada):
    return numeros(publicada) > numeros(instalada)


def mirar(timeout=10):
    """Le pregunta a GitHub por la última release. None si no hay nada nuevo.

    Cualquier fallo se traga sin ruido: sin internet, GitHub caído, un
    repositorio todavía sin releases o una respuesta con otra forma. No
    enterarse de una versión nueva es un inconveniente; tumbar el ciclo de
    sincronización por intentarlo sería un problema de verdad.
    """
    # La copia de desarrollo —la que corre desde la carpeta del repositorio, sin
    # pasar por el instalador— no se actualiza desde GitHub: su código ES el que
    # luego se publica. Ofrecerle una versión nueva sería invitarla a
    # reemplazarse a sí misma por algo más viejo que lo que hay en el editor.
    if not (config.PROJECT_DIR / "VERSION").exists():
        return None
    try:
        pedido = urllib.request.Request(
            API_RELEASE,
            headers={
                "Accept": "application/vnd.github+json",
                # GitHub rechaza las peticiones sin User-Agent.
                "User-Agent": f"CalSync/{instalada()}",
            },
        )
        with urllib.request.urlopen(pedido, timeout=timeout) as respuesta:
            datos = json.loads(respuesta.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 — mirar si hay versión nueva nunca rompe nada
        return None

    if not isinstance(datos, dict):
        return None
    etiqueta = str(datos.get("tag_name") or "").strip()
    if not etiqueta or not hay_novedad(instalada(), etiqueta):
        return None
    return {
        "version": etiqueta.lstrip("vV"),
        "url": datos.get("html_url") or f"https://github.com/{REPO}/releases",
    }


def revisar(conn, db):
    """Mira y guarda el resultado donde el dashboard lo va a buscar.

    Recibe `db` en vez de importarlo para no cruzar los módulos: db no sabe
    nada de versiones y este no necesita saber nada de SQLite.
    """
    novedad = mirar()
    db.set_setting(conn, "update_available", novedad)
    return novedad
