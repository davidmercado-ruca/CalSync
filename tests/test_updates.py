"""
Pruebas del aviso de versión nueva.

Lo que aquí se protege no es que la franja se vea bonita, sino las dos formas
en que esto podría mentirle a alguien: decir que hay una versión nueva cuando
no la hay —y dejar a todo el equipo con un aviso que no se va nunca— o callarse
una que sí existe.
"""

import json
import pathlib
import re

import pytest
from fastapi.testclient import TestClient

from calsync import app as appmod
from calsync import config, db, updates


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    conn = db.connect()
    db.upsert_account(conn, "d@ruca.co", "Ruca", json.dumps({"t": "x"}))
    db.ensure_pairs(conn)
    conn.commit()
    conn.close()
    yield TestClient(appmod.app)


# --- El instalador --------------------------------------------------------------

def test_ninguna_variable_pegada_a_un_caracter_de_varios_bytes():
    """macOS trae bash 3.2, y se come el primer byte dentro del nombre.

    Pasó de verdad y tumbó la primera instalación real: `$TAG…` se leyó como
    una variable `TAG?` que no existe y, con `set -u`, la instalación murió
    antes de bajar nada. Ninguna prueba iba a verlo, porque el contenedor donde
    se corren tiene bash 5, que sí entiende UTF-8 al delimitar un nombre.

    Las llaves lo zanjan. Esta prueba vigila que no vuelva a colarse ninguna.
    """
    texto = (pathlib.Path(__file__).parent.parent / "install.sh").read_text(encoding="utf-8")
    pegadas = re.findall(r"\$[A-Za-z_][A-Za-z0-9_]*(?=[^\x00-\x7f])", texto)
    assert not pegadas, f"escríbelas con llaves, ${{ASI}}: {pegadas}"


# --- Comparar versiones -------------------------------------------------------

def test_una_version_mas_alta_es_novedad():
    assert updates.hay_novedad("1.2.0", "v1.3.0")
    assert updates.hay_novedad("1.2.0", "v2.0.0")
    assert updates.hay_novedad("1.2.3", "v1.2.4")


def test_la_misma_version_no_es_novedad():
    assert not updates.hay_novedad("1.2.0", "v1.2.0")
    # La `v` de la etiqueta no cuenta: es adorno de GitHub, no parte del número.
    assert not updates.hay_novedad("1.2.0", "1.2.0")


def test_una_version_mas_baja_no_es_novedad():
    """Volver atrás una release no debe empujar a nadie a «actualizar»."""
    assert not updates.hay_novedad("1.3.0", "v1.2.0")


def test_doce_es_mayor_que_nueve():
    """La comparación que un orden alfabético haría al revés.

    Este es el error que de verdad iba a pasar: «1.12.0» es menor que «1.9.0»
    como texto, y las versiones de dos cifras son las que más se publican.
    """
    assert updates.hay_novedad("1.9.0", "v1.12.0")
    assert not updates.hay_novedad("1.12.0", "v1.9.0")


def test_una_etiqueta_con_forma_rara_no_rompe_nada():
    assert updates.numeros("") == (0,)
    assert updates.numeros(None) == (0,)
    assert updates.numeros("release-2024") == (2024,)


# --- De dónde sale la versión instalada ----------------------------------------

def test_manda_el_archivo_que_dejo_el_instalador(tmp_path, monkeypatch):
    """El número que cuenta es el que bajó el instalador, no el del código.

    Sin esto, publicar una etiqueta y olvidar subir la constante a mano dejaría
    a todo el mundo viendo para siempre un aviso que ya aplicó.
    """
    monkeypatch.setattr(config, "PROJECT_DIR", tmp_path)
    (tmp_path / "VERSION").write_text("1.7.0\n")
    assert updates.instalada() == "1.7.0"


def test_sin_ese_archivo_vale_la_constante(tmp_path, monkeypatch):
    """La copia de desarrollo corre desde el repositorio y nunca se instala."""
    from calsync import __version__
    monkeypatch.setattr(config, "PROJECT_DIR", tmp_path)
    assert updates.instalada() == __version__


# --- La franja ------------------------------------------------------------------

def test_sin_novedad_no_hay_franja(cliente):
    assert "Update now" not in cliente.get("/").text


def test_con_novedad_aparece_la_franja(cliente, tmp_path):
    conn = db.connect()
    db.set_setting(conn, "update_available",
                   {"version": "9.9.9", "url": "https://example.invalid/r"})
    conn.close()
    html = cliente.get("/").text
    assert "CalSync 9.9.9 is available" in html
    assert "Update now" in html
    assert "https://example.invalid/r" in html


def test_la_version_actual_se_ve_siempre(cliente):
    """Lo primero que hay que preguntar cuando alguien reporta algo raro."""
    from calsync import __version__
    assert f"v{__version__}" in cliente.get("/").text


# --- El botón --------------------------------------------------------------------

def test_actualizar_no_instala_nada_dentro_de_la_peticion(cliente, monkeypatch):
    """La respuesta sale antes que el instalador, y el instalador va aparte.

    Si se lanzara aquí mismo, el instalador daría de baja este proceso y la
    página nunca llegaría al navegador: verías un error justo cuando todo iba
    bien.
    """
    lanzados = []
    monkeypatch.setattr(appmod.threading, "Timer",
                        lambda segundos, fn: type("T", (), {"start": lambda s: lanzados.append(fn)})())
    r = cliente.post("/update")
    assert r.status_code == 200
    assert "Updating CalSync" in r.text
    assert lanzados == [appmod._actualizar_de_verdad]


def test_actualizar_queda_anotado_en_el_registro(cliente, monkeypatch):
    monkeypatch.setattr(appmod.threading, "Timer",
                        lambda segundos, fn: type("T", (), {"start": lambda s: None})())
    cliente.post("/update")
    conn = db.connect()
    try:
        acciones = [f["action"] for f in db.recent_log(conn, 20)]
    finally:
        conn.close()
    assert "actualizando" in acciones


def test_la_copia_de_desarrollo_nunca_recibe_el_aviso(tmp_path, monkeypatch):
    """Sin archivo VERSION, esto corre desde el repositorio: no hay nada que bajar.

    Si avisara, el botón reemplazaría el código del editor por la última
    release, que es más vieja que lo que se está escribiendo.
    """
    monkeypatch.setattr(config, "PROJECT_DIR", tmp_path)
    def no_deberia_llamarse(*a, **k):
        raise AssertionError("no debería preguntarle a GitHub")
    monkeypatch.setattr(updates.urllib.request, "urlopen", no_deberia_llamarse)
    assert updates.mirar() is None


def test_un_github_caido_no_tumba_nada(tmp_path, monkeypatch):
    """Sin internet no hay aviso, y eso es todo lo que pasa."""
    monkeypatch.setattr(config, "PROJECT_DIR", tmp_path)
    (tmp_path / "VERSION").write_text("1.0.0\n")

    def explota(*a, **k):
        raise OSError("no hay red")
    monkeypatch.setattr(updates.urllib.request, "urlopen", explota)
    assert updates.mirar() is None
