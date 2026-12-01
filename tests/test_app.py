"""
Pruebas del dashboard: que cada pantalla cargue y que cada formulario guarde
lo que dice guardar.

Las 109 pruebas del motor cubren la lógica de sincronización, pero ninguna
tocaba la plantilla ni las rutas. Un error de Jinja o un campo de formulario
mal nombrado no rompía ninguna prueba y sí rompía la herramienta.

Nada de esto habla con Google: el dashboard solo lee la base local.
"""

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from calsync import app as appmod
from calsync import config, db, habits


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    conn = db.connect()
    for etiqueta, correo in [("Ruca", "d@ruca.co"), ("Galactic", "d@galactic.co"),
                             ("Personal", "yo@gmail.com")]:
        db.upsert_account(conn, correo, etiqueta, json.dumps({"t": "x"}))
    db.ensure_pairs(conn)
    conn.commit()
    conn.close()
    # Sin `with`: así no arranca el lifespan, que montaría el reloj de fondo
    # y saldría a hablar con Google a los cinco segundos.
    yield TestClient(appmod.app)


def abrir(tmp_path):
    return db.connect()


# --- Que cada pantalla cargue ------------------------------------------------

def test_el_dashboard_carga_con_todas_sus_secciones(cliente):
    html = cliente.get("/").text
    for seccion in ("dashboard", "blocks", "accounts", "sharing", "general", "danger"):
        assert f'id="p-{seccion}"' in html


def test_lo_escondido_se_esconde_de_verdad(cliente):
    """`hidden` es del navegador, pero un `display` propio le gana.

    Sin esta regla, `.confirmar` —que tiene su propio display— enseñaba
    «Discard changes» y «Keep editing» desde que abría la página.
    """
    assert "[hidden]{display:none!important}" in cliente.get("/").text


def test_el_calendario_separa_sus_piezas(cliente):
    """El `gap` de la sección solo llega a sus hijos directos.

    El calendario entero vive dentro de #calWrap —para poder reemplazarlo al
    cambiar de semana—, así que la sección ve un solo hijo y dentro los
    controles, la leyenda, la rejilla y el pie quedaban pegados.
    """
    assert "#calWrap{display:flex;flex-direction:column;gap:" in cliente.get("/").text


def test_no_queda_jinja_sin_renderizar(cliente):
    """Una llave sin cerrar no rompe la página: la imprime tal cual."""
    html = cliente.get("/").text
    assert "{{" not in html and "{%" not in html


def test_los_textos_estan_en_ingles_americano(cliente):
    html = cliente.get("/").text
    for britanico in ("colour", "Colour", "organisation", "behaviour"):
        assert britanico not in html


def test_las_instrucciones_para_conectar_no_se_quedan_a_medias(cliente):
    """Quien conecta su correo puede no haber visto nunca una pantalla de
    OAuth. Sin el 'Advanced' se queda atascado en la advertencia de Google."""
    html = " ".join(cliente.get("/").text.split())   # como lo colapsa el navegador
    assert "the app is not verified" in html
    assert 'Continue via <b>"Advanced"</b>' in html


@pytest.mark.parametrize("url", ["/", "/?week=1", "/?week=-3", "/?week=99",
                                 "/?week=0&meetings=0", "/api/status"])
def test_las_urls_del_calendario_responden(cliente, url):
    assert cliente.get(url).status_code == 200


# --- Guardar un bloque -------------------------------------------------------

def test_guardar_un_bloque_no_toca_los_demas(cliente, tmp_path):
    """El guardado era de los seis a la vez y borraba todas las posiciones ya
    decididas, así que cambiarle la ventana al almuerzo reubicaba el ejercicio
    sin que nadie lo pidiera."""
    conn = db.connect()
    lunch = next(h for h in db.habits(conn) if "Lunch" in h["name"])
    otro = next(h for h in db.habits(conn) if "Exercise" in h["name"])
    antes = dict(otro)
    conn.close()

    r = cliente.post(f"/block/{lunch['id']}", data={
        "name": "🍽 Almuerzo", "kind": "flexible", "w0": "12:00", "w1": "14:30",
        "pref": "13:00", "ideal": "60", "min": "45", "per_week": "3",
        "color": "4", "day_0": "on", "day_1": "on", "enabled": "on",
    }, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].endswith("#blocks")

    conn = db.connect()
    lunch2 = conn.execute("SELECT * FROM habits WHERE id = ?", (lunch["id"],)).fetchone()
    otro2 = conn.execute("SELECT * FROM habits WHERE id = ?", (otro["id"],)).fetchone()
    assert lunch2["name"] == "🍽 Almuerzo"
    assert (lunch2["window_start"], lunch2["window_end"]) == ("12:00", "14:30")
    assert lunch2["ideal_minutes"] == 60 and lunch2["min_minutes"] == 45
    assert lunch2["per_week"] == 3 and lunch2["days"] == "0,1"
    for campo in ("name", "window_start", "window_end", "ideal_minutes", "per_week", "days"):
        assert otro2[campo] == antes[campo], f"se movió {campo} del bloque de al lado"
    conn.close()


def test_un_bloque_fijo_no_guarda_un_minimo_menor_que_su_duracion(cliente):
    """Un bloque de hora fija no se recorta, así que su mínimo ES su duración.
    El formulario ni siquiera manda el campo: se deshabilita en pantalla."""
    conn = db.connect()
    tarde = next(h for h in db.habits(conn) if "Not available" in h["name"])
    conn.close()

    cliente.post(f"/block/{tarde['id']}", data={
        "name": tarde["name"], "kind": "fixed", "pref": "17:00",
        "ideal": "180", "per_week": "0", "enabled": "on", "day_0": "on",
    })
    conn = db.connect()
    fila = conn.execute("SELECT * FROM habits WHERE id = ?", (tarde["id"],)).fetchone()
    assert fila["min_minutes"] == fila["ideal_minutes"] == 180
    conn.close()


def test_guardar_un_bloque_solo_reabre_sus_propias_posiciones(cliente):
    conn = db.connect()
    lunch = next(h for h in db.habits(conn) if "Lunch" in h["name"])
    ejercicio = next(h for h in db.habits(conn) if "Exercise" in h["name"])
    dia = habits.hoy().isoformat()
    for hid in (lunch["id"], ejercicio["id"]):
        conn.execute(
            "INSERT INTO habit_slots (habit_id, day, start_local, minutes) VALUES (?, ?, ?, 60)",
            (hid, dia, habits.local(habits.hoy(), habits.hhmm("13:00")).isoformat()))
    conn.commit()
    conn.close()

    # Sin seguir el redirect a propósito: el GET del dashboard vuelve a decidir
    # las posiciones de todos, y taparía justo lo que se quiere comprobar.
    cliente.post(f"/block/{lunch['id']}", follow_redirects=False, data={
        "name": lunch["name"], "kind": "flexible", "w0": "12:00", "w1": "15:00",
        "ideal": "90", "min": "60", "per_week": "0", "enabled": "on", "day_0": "on"})

    conn = db.connect()
    quedan = {r["habit_id"] for r in conn.execute("SELECT habit_id FROM habit_slots")}
    assert lunch["id"] not in quedan, "la posición del bloque editado debe recalcularse"
    assert ejercicio["id"] in quedan, "la del bloque de al lado no se toca"
    conn.close()


# --- Guardar ajustes ---------------------------------------------------------

def test_general_guarda_modo_y_reglas(cliente):
    r = cliente.post("/settings/general", data={
        "simulation": "on", "skip_all_day": "on", "skip_tags": "[nosync], [privado]",
        "skip_keywords": "",
    }, follow_redirects=False)
    assert r.headers["location"].endswith("#general")

    conn = db.connect()
    ajustes = db.all_settings(conn)
    assert ajustes["simulation"] is True
    assert ajustes["rules"]["skip_all_day"] is True
    assert ajustes["rules"]["skip_transparent"] is False   # no venía marcado
    assert ajustes["rules"]["skip_tags"] == ["[nosync]", "[privado]"]
    assert ajustes["rules"]["skip_keywords"] == []
    conn.close()


def test_sharing_guarda_pares_palabra_color_y_notas(cliente):
    conn = db.connect()
    ids = [a["id"] for a in db.accounts(conn)]
    conn.close()
    o, d = ids[0], ids[1]

    r = cliente.post("/settings/sharing", data={
        "busy_word": "Ocupado", "mirror_color": "5",
        "mirror_note": "nota espejo", "habit_note": "nota bloque",
        f"pair_{o}_{d}": "on", f"mode_{o}_{d}": "custom",
        f"label_{o}_{d}": "Work", f"share_{o}_{d}": "on",
    }, follow_redirects=False)
    assert r.headers["location"].endswith("#sharing")

    conn = db.connect()
    ajustes = db.all_settings(conn)
    assert ajustes["busy_word"] == "Ocupado"
    assert ajustes["mirror_color"] == "5"
    assert ajustes["mirror_note"] == "nota espejo"
    assert ajustes["habit_note"] == "nota bloque"
    par = ajustes["detail_pairs"][f"{o}|{d}"]
    assert par == {"mode": "custom", "label": "Work", "share": True}
    conn.close()


def test_la_palabra_de_ocupado_nunca_queda_vacia(cliente):
    """Un espejo sin título sería un evento en blanco en el calendario ajeno."""
    cliente.post("/settings/sharing", data={"busy_word": "   "})
    conn = db.connect()
    assert db.get_setting(conn, "busy_word") == "Busy"
    conn.close()


def test_cada_formulario_vuelve_a_su_propia_seccion(cliente):
    conn = db.connect()
    hid = db.habits(conn)[0]["id"]
    conn.close()
    esperado = [
        ("/settings/general", {}, "#general"),
        ("/settings/sharing", {}, "#sharing"),
        (f"/block/{hid}", {"kind": "flexible", "ideal": "60"}, "#blocks"),
        ("/blocks/new", {"nombre": "Nuevo"}, "#blocks"),
        ("/trash/dismiss", {}, "#blocks"),
    ]
    for ruta, datos, destino in esperado:
        r = cliente.post(ruta, data=datos, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"].endswith(destino), f"{ruta} fue a {r.headers['location']}"


def test_borrar_y_deshacer_un_bloque(cliente):
    conn = db.connect()
    victima = next(h for h in db.habits(conn) if "Reading" in h["name"])
    conn.close()

    cliente.post(f"/block/{victima['id']}/delete")
    conn = db.connect()
    assert not [h for h in db.habits(conn) if h["id"] == victima["id"]]
    assert db.get_setting(conn, "papelera")["name"] == victima["name"]
    conn.close()

    cliente.post("/trash/restore")
    conn = db.connect()
    assert any(h["name"] == victima["name"] for h in db.habits(conn))
    assert db.get_setting(conn, "papelera") is None
    conn.close()


def test_la_limpieza_total_exige_la_palabra_exacta(cliente):
    r = cliente.post("/wipe", data={"confirmacion": "borrar porfa"}, follow_redirects=False)
    assert r.headers["location"].endswith("#danger")
    conn = db.connect()
    assert any(l["action"] == "limpieza_cancelada" for l in db.recent_log(conn, 10))
    conn.close()


# --- El calendario que cambia sin recargar ----------------------------------

def test_la_ruta_week_devuelve_solo_el_calendario(cliente):
    """Es lo que pide el dashboard al pulsar una flecha. Si devolviera la
    página entera, meterla dentro de sí misma rompería el documento."""
    r = cliente.get("/week?week=1")
    assert r.status_code == 200
    html = r.text
    assert 'class="cal-barra"' in html, "debe traer el calendario"
    assert "<html" not in html and "<nav" not in html, "y nada más"


def test_las_flechas_no_llevan_la_preferencia_de_reuniones(cliente):
    """La preferencia se anota durante una lectura, así que ninguna dirección
    navegable puede llevarla dentro: bastaría con que el navegador precargara
    un enlace al pasar el ratón para cambiarla sin que nadie la toque."""
    import re
    html = cliente.get("/").text
    for enlace in re.findall(r'href="(/\?week=[^"]*)"', html):
        assert "meetings" not in enlace, f"la flecha {enlace} lleva la preferencia"


def test_la_casilla_de_reuniones_se_recuerda(cliente):
    conn = db.connect()
    assert db.get_setting(conn, "show_meetings") is True, "por defecto se muestran"
    conn.close()

    cliente.get("/?meetings=0")
    conn = db.connect()
    assert db.get_setting(conn, "show_meetings") is False
    conn.close()

    # Y una carga sin el parámetro respeta lo guardado.
    html = cliente.get("/").text
    assert 'id="verReuniones"' in html
    assert 'id="verReuniones" checked' not in html.replace("\n", " ")

    cliente.get("/?meetings=1")
    conn = db.connect()
    assert db.get_setting(conn, "show_meetings") is True
    conn.close()


# --- El copy no asume cuántas cuentas hay -----------------------------------

def test_el_copy_cuenta_los_calendarios_conectados(cliente):
    html = " ".join(cliente.get("/").text.split())
    assert "all 3 calendars" in html
    for supuesto in ("three calendars", "three accounts", "all 1 calendars",
                     "all 2 calendars"):
        assert supuesto not in html


def test_con_dos_cuentas_dice_both_y_con_una_no_cuenta(cliente):
    conn = db.connect()
    ids = [a["id"] for a in db.accounts(conn)]
    conn.close()

    cliente.post(f"/account/{ids[2]}/disconnect")
    html = " ".join(cliente.get("/").text.split())
    assert "both calendars" in html and "all 2 calendars" not in html

    cliente.post(f"/account/{ids[1]}/disconnect")
    html = " ".join(cliente.get("/").text.split())
    assert "your calendar" in html and "calendars" not in html.split("Danger zone")[0][-400:]
    # Con un solo calendario, la promesa de ver varios a la vez sobra.
    assert "which no single Google Calendar can show you" not in html


def test_el_ejemplo_de_la_palabra_busy_no_nombra_una_cuenta(cliente):
    """Elegía la primera cuenta conectada, así que para alguien con varias el
    ejemplo era falso la mayoría de las veces."""
    html = " ".join(cliente.get("/").text.split())
    assert "followed by the name of the calendar it came from" in html
    assert '"Busy (Ruca)"' not in html


def test_el_pie_nombra_el_primer_evento_no_donde_abre_el_scroll(cliente):
    conn = db.connect()
    lunch = next(h for h in db.habits(conn) if "Lunch" in h["name"])
    dia = habits.hoy()
    conn.execute(
        "INSERT INTO habit_slots (habit_id, day, start_local, minutes) VALUES (?, ?, ?, 60)",
        (lunch["id"], dia.isoformat(), habits.local(dia, habits.hhmm("05:00")).isoformat()))
    conn.commit()
    conn.close()

    html = " ".join(cliente.get("/week?week=0").text.split())
    assert "Earliest this week is 5am" in html, "nombra el evento"
    assert "Opens at" not in html


def test_general_guarda_la_regla_de_eventos_largos(cliente):
    r = cliente.post("/settings/general", data={
        "skip_long": "on", "long_hours": "9", "skip_tags": "", "skip_keywords": "",
    }, follow_redirects=False)
    assert r.headers["location"].endswith("#general")

    conn = db.connect()
    reglas = db.all_settings(conn)["rules"]
    assert reglas["skip_long"] is True and reglas["long_hours"] == 9
    conn.close()


@pytest.mark.parametrize("basura", ["", "doce", "0", "99", "-3"])
def test_las_horas_invalidas_no_rompen_el_ajuste(cliente, basura):
    """Un número imposible no puede dejar la regla en un estado que el motor no
    sepa leer: se queda el que ya estaba guardado."""
    cliente.post("/settings/general", data={
        "skip_long": "on", "long_hours": "10", "skip_tags": "", "skip_keywords": "",
    })
    cliente.post("/settings/general", data={
        "skip_long": "on", "long_hours": basura, "skip_tags": "", "skip_keywords": "",
    })
    conn = db.connect()
    assert db.all_settings(conn)["rules"]["long_hours"] == 10
    conn.close()


def test_la_regla_de_eventos_largos_aparece_en_general(cliente):
    html = cliente.get("/").text
    assert "Events too long to be a meeting" in html
    assert 'name="long_hours"' in html and 'name="skip_long"' in html


# --- Ignorar un evento desde el conflicto ------------------------------------

def test_ignorar_y_deshacer_desde_el_dashboard(cliente):
    conn = db.connect()
    cuenta = conn.execute("SELECT id FROM accounts").fetchone()["id"]
    conn.close()

    r = cliente.post("/events/ignore", data={
        "account_id": str(cuenta), "event_id": "janina",
        "summary": "Janina OOO", "account": "Ruca",
    }, follow_redirects=False)
    assert r.headers["location"].endswith("#dashboard")

    html = cliente.get("/").text
    assert "Muted by you" in html and "Janina OOO" in html
    assert "Stop ignoring" in html

    cliente.post("/events/unignore", data={"account_id": str(cuenta), "event_id": "janina"})
    assert "Muted by you" not in cliente.get("/").text


def test_descartar_y_recuperar_un_choque(cliente):
    datos = {"a_account": "1", "a_event": "uno", "b_account": "2", "b_event": "dos",
             "a_title": "Scrum", "b_title": "Standup"}
    r = cliente.post("/overlaps/dismiss", data=datos, follow_redirects=False)
    assert r.headers["location"].endswith("#dashboard")

    html = cliente.get("/").text
    assert "Warning dismissed" in html and "Show again" in html

    cliente.post("/overlaps/undismiss", data=datos)
    assert "Warning dismissed" not in cliente.get("/").text


def test_la_lista_de_silenciados_no_aparece_vacia(cliente):
    """Una sección permanentemente vacía es ruido: solo existe si silenciaste
    algo."""
    assert "Muted by you" not in cliente.get("/").text


def test_ignorar_no_toca_el_plan_al_guardar(cliente):
    """La ruta solo escribe y vuelve. `compute_plan` escribe en la base, así
    que llamarla para mirar es la forma de corromper el estado sin darse
    cuenta."""
    conn = db.connect()
    cuenta = conn.execute("SELECT id FROM accounts").fetchone()["id"]
    antes = conn.execute("SELECT COUNT(*) c FROM habit_slots").fetchone()["c"]
    conn.close()

    # Sin seguir el redirect: lo que se mide es la ruta sola. Siguiéndolo se
    # carga el dashboard, que sí recalcula —y debe hacerlo.
    cliente.post("/events/ignore", data={
        "account_id": str(cuenta), "event_id": "x", "summary": "X", "account": "Ruca"},
        follow_redirects=False)

    conn = db.connect()
    assert conn.execute("SELECT COUNT(*) c FROM habit_slots").fetchone()["c"] == antes
    conn.close()


def test_sync_now_nunca_devuelve_una_pagina_de_error(cliente, monkeypatch):
    """Un ciclo que falla tiene que volver al dashboard con el fallo en el log,
    no dejarte mirando un Internal Server Error."""
    def explota(**_):
        raise RuntimeError("Google dijo que no")

    monkeypatch.setattr(appmod, "cycle_job", explota)
    r = cliente.post("/sync", data={}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("#dashboard")

    conn = db.connect()
    registro = [x["action"] for x in conn.execute("SELECT action FROM oplog")]
    conn.close()
    assert "error_ciclo" in registro


def test_desconectar_no_deja_trabajo_fantasma(cliente):
    """Una cuenta desconectada conservaba su contabilidad, así que el plan
    pedía borrar sus eventos en cada ciclo y el aplicador los saltaba en
    silencio —la cuenta está apagada—. El trabajo pendiente no bajaba nunca."""
    conn = db.connect()
    cuentas = {a["label"]: a["id"] for a in db.accounts(conn)}
    fuera, otra = cuentas["Galactic"], cuentas["Ruca"]
    conn.execute(
        "INSERT INTO mirrors (source_account_id, source_event_id, target_account_id, "
        "target_event_id, payload_hash, updated_at) VALUES (?, 'e1', ?, 'x1', 'h', 'ahora')",
        (otra, fuera))
    conn.execute(
        "INSERT INTO mirrors (source_account_id, source_event_id, target_account_id, "
        "target_event_id, payload_hash, updated_at) VALUES (?, 'e2', ?, 'x2', 'h', 'ahora')",
        (fuera, otra))
    conn.execute(
        "INSERT INTO habit_blocks (habit_id, day, account_id, event_id, payload_hash, "
        "updated_at) VALUES (1, '2026-11-09', ?, 'b1', 'h', 'ahora')", (fuera,))
    conn.commit()
    conn.close()

    cliente.post(f"/account/{fuera}/disconnect", follow_redirects=False)

    conn = db.connect()
    assert conn.execute("SELECT enabled FROM accounts WHERE id = ?",
                        (fuera,)).fetchone()["enabled"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM mirrors WHERE source_account_id = ? "
                        "OR target_account_id = ?", (fuera, fuera)).fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM habit_blocks WHERE account_id = ?",
                        (fuera,)).fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM mirrors").fetchone()["c"] == 0, (
        "los dos espejos de esta prueba tocaban a la cuenta, así que se van los dos"
    )
    conn.close()


def test_desconectar_una_cuenta_sin_permiso_no_llama_a_google(cliente, monkeypatch):
    """Se desconecta una cuenta justo cuando ya no responde. Si desconectar
    necesitara hablar con Google, sería imposible quitarla."""
    monkeypatch.setattr(appmod.google_cal, "service_for", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("desconectar no puede salir a internet")))
    conn = db.connect()
    cuenta = db.accounts(conn)[0]["id"]
    conn.close()
    r = cliente.post(f"/account/{cuenta}/disconnect", follow_redirects=False)
    assert r.status_code == 303


# --- La tanda de UX ----------------------------------------------------------

def test_el_placeholder_de_la_cuenta_nueva_pregunta(cliente):
    assert "What’s the name of your account? (e.g. Work)" in cliente.get("/").text


def test_la_pildora_del_modo_ofrece_el_otro_estado(cliente):
    """Cerrada enseña dónde estás; abierta, a dónde vas. Si las dos dijeran lo
    mismo, el desplegable no estaría enseñando nada."""
    html = cliente.get("/").text
    assert 'id="modoBtn"' in html and 'action="/settings/mode"' in html
    assert "Live · syncing" in html and "Dry run" in html


def test_el_modo_se_cambia_sin_tocar_las_reglas(cliente):
    """La trampa de hacerlo con la ruta de General: reconstruye el diccionario
    entero con lo que venga del formulario, así que un envío parcial habría
    borrado los tags y la regla de eventos largos."""
    cliente.post("/settings/general", data={
        "skip_long": "on", "long_hours": "9",
        "skip_tags": "[nosync], [privado]", "skip_keywords": "secreto"})

    r = cliente.post("/settings/mode", data={"simulation": "on"}, follow_redirects=False)
    assert r.headers["location"].endswith("#dashboard")

    conn = db.connect()
    ajustes = db.all_settings(conn)
    conn.close()
    assert ajustes["simulation"] is True
    assert ajustes["rules"]["skip_tags"] == ["[nosync]", "[privado]"]
    assert ajustes["rules"]["skip_keywords"] == ["secreto"]
    assert ajustes["rules"]["long_hours"] == 9


def test_renombrar_una_cuenta(cliente):
    conn = db.connect()
    cuenta = db.accounts(conn)[0]["id"]
    conn.close()

    r = cliente.post(f"/account/{cuenta}/rename", data={"label": "  Work  "},
                     follow_redirects=False)
    assert r.headers["location"].endswith("#accounts")

    conn = db.connect()
    assert db.account(conn, cuenta)["label"] == "Work", "se guarda sin espacios sobrantes"
    conn.close()


def test_un_nombre_vacio_no_borra_el_que_habia(cliente):
    conn = db.connect()
    cuenta = db.accounts(conn)[0]["id"]
    antes = db.account(conn, cuenta)["label"]
    conn.close()

    cliente.post(f"/account/{cuenta}/rename", data={"label": "   "})

    conn = db.connect()
    assert db.account(conn, cuenta)["label"] == antes
    conn.close()


def test_renombrar_cambia_el_titulo_de_sus_espejos(cliente):
    """No es solo una etiqueta: un espejo «Busy only» se titula «Busy (Ruca)»,
    así que renombrar reescribe lo que leen los demás."""
    from calsync import engine
    conn = db.connect()
    cuenta = db.account(conn, db.accounts(conn)[0]["id"])
    evt = {"summary": "Comité", "event_id": "e1", "start_raw": "{}", "end_raw": "{}"}

    cuerpo, _ = engine.mirror_payload(cuenta, evt, {"mode": "busy"}, "Busy")
    assert f"Busy ({cuenta['label']})" in cuerpo["summary"]

    conn.execute("UPDATE accounts SET label = 'Work' WHERE id = ?", (cuenta["id"],))
    conn.commit()
    otro, _ = engine.mirror_payload(db.account(conn, cuenta["id"]), evt,
                                    {"mode": "busy"}, "Busy")
    assert "Busy (Work)" in otro["summary"] and otro["summary"] != cuerpo["summary"], (
        "renombrar cambia lo que leen los demás, no solo lo que lees tú"
    )
    conn.close()


def test_la_tanda_de_ux_esta_en_la_pagina(cliente):
    html = cliente.get("/").text
    assert "punto-pest" in html, "el punto de la pestaña"
    assert "data-cancelar-ajustes" in html, "Cancel junto a Save"
    assert ".campo.sucio" in html, "el renglón teñido"
    assert "data-renombrar" in html, "renombrar una cuenta"


def test_apagar_exige_la_palabra_exacta(cliente, monkeypatch):
    llamado = {"n": 0}
    monkeypatch.setattr(appmod.threading, "Timer",
                        lambda *a, **k: type("T", (), {"start": lambda s: llamado.__setitem__("n", llamado["n"] + 1)})())

    cliente.post("/shutdown", data={"confirmacion": "apagalo"}, follow_redirects=False)
    assert llamado["n"] == 0, "una palabra que no es la pedida no apaga nada"

    r = cliente.post("/shutdown", data={"confirmacion": "apagar"}, follow_redirects=False)
    assert r.headers["location"].endswith("#danger")
    assert llamado["n"] == 1, "la palabra correcta sí, sin distinguir mayúsculas"


def test_apagar_no_borra_nada(cliente, monkeypatch):
    """Apagar y borrar viven en la misma tarjeta; conviene que no se parezcan
    en nada más."""
    monkeypatch.setattr(appmod.threading, "Timer",
                        lambda *a, **k: type("T", (), {"start": lambda s: None})())
    conn = db.connect()
    antes = (conn.execute("SELECT COUNT(*) c FROM habits").fetchone()["c"],
             conn.execute("SELECT COUNT(*) c FROM accounts").fetchone()["c"])
    conn.close()

    cliente.post("/shutdown", data={"confirmacion": "APAGAR"}, follow_redirects=False)

    conn = db.connect()
    assert (conn.execute("SELECT COUNT(*) c FROM habits").fetchone()["c"],
            conn.execute("SELECT COUNT(*) c FROM accounts").fetchone()["c"]) == antes
    assert db.all_settings(conn)["simulation"] is True, (
        "ni se toca el modo: una instalación nueva nace en dry run y sigue ahí"
    )
    conn.close()


def test_las_palabras_de_seguridad_siguen_en_espanol(cliente):
    html = cliente.get("/").text
    assert "APAGAR" in html and "BORRAR" in html


# --- Arrastrar un bloque en el calendario ------------------------------------

def mueve(cliente, habit_id, day, to_day, start):
    return cliente.post("/blocks/move", data={
        "habit_id": str(habit_id), "day": day, "to_day": to_day, "start": start})


def pon_slot(conn, habit_id, dia, hhmm, minutos=90, by_hand=0):
    conn.execute(
        "INSERT OR REPLACE INTO habit_slots (habit_id, day, start_local, minutes, by_hand) "
        "VALUES (?, ?, ?, ?, ?)",
        (habit_id, dia.isoformat(),
         habits.local(dia, habits.hhmm(hhmm)).isoformat(), minutos, by_hand))
    conn.commit()


def test_arrastrar_dentro_del_mismo_dia(cliente):
    """Produce el mismo estado que mover el bloque desde Google: hora nueva y
    marcado a mano, que es lo que lo exime de su ventana."""
    conn = db.connect()
    h = db.habits(conn)[0]["id"]
    manana = habits.hoy() + timedelta(days=1)
    pon_slot(conn, h, manana, "13:00")
    conn.close()

    r = mueve(cliente, h, manana.isoformat(), manana.isoformat(), "15:30")
    assert r.json() == {"ok": True}

    conn = db.connect()
    fila = conn.execute("SELECT * FROM habit_slots WHERE habit_id = ? AND day = ?",
                        (h, manana.isoformat())).fetchone()
    conn.close()
    assert fila["start_local"].endswith("15:30:00-05:00") or "15:30" in fila["start_local"]
    assert fila["by_hand"] == 1
    assert fila["minutes"] == 90, "arrastrar cambia la hora, nunca la duración"


def test_arrastrar_a_un_dia_libre_vacia_el_de_origen(cliente):
    """Mover es sacarlo de donde estaba. Sin la marca de saltado, el siguiente
    ciclo vuelve a llenar el día de origen y «mover» se lee como «copiar»."""
    conn = db.connect()
    h = db.habits(conn)[0]["id"]
    manana = habits.hoy() + timedelta(days=1)
    pasado_manana = habits.hoy() + timedelta(days=2)
    pon_slot(conn, h, manana, "13:00")
    conn.close()

    assert mueve(cliente, h, manana.isoformat(),
                 pasado_manana.isoformat(), "09:00").json() == {"ok": True}

    conn = db.connect()
    dias = {r["day"] for r in conn.execute(
        "SELECT day FROM habit_slots WHERE habit_id = ?", (h,))}
    saltados = {r["day"] for r in conn.execute(
        "SELECT day FROM habit_skips WHERE habit_id = ?", (h,))}
    conn.close()
    assert pasado_manana.isoformat() in dias and manana.isoformat() not in dias
    assert saltados == {manana.isoformat()}, "solo esa fecha, no ese día de la semana"


def test_un_arrastre_nunca_borra_un_bloque(cliente):
    """La garantía entera del gesto. Si el día de destino ya tiene este bloque,
    no hay dónde ponerlo y no se toca nada."""
    conn = db.connect()
    h = db.habits(conn)[0]["id"]
    uno = habits.hoy() + timedelta(days=1)
    dos = habits.hoy() + timedelta(days=2)
    pon_slot(conn, h, uno, "13:00")
    pon_slot(conn, h, dos, "14:00")
    antes = {r["day"]: r["start_local"] for r in conn.execute(
        "SELECT day, start_local FROM habit_slots WHERE habit_id = ?", (h,))}
    conn.close()

    r = mueve(cliente, h, uno.isoformat(), dos.isoformat(), "16:00")
    assert r.status_code == 409 and r.json()["ok"] is False
    assert "already has" in r.json()["why"]

    conn = db.connect()
    assert {r["day"]: r["start_local"] for r in conn.execute(
        "SELECT day, start_local FROM habit_slots WHERE habit_id = ?", (h,))} == antes
    assert not list(conn.execute("SELECT 1 FROM habit_skips")), "ni se salta el de origen"
    conn.close()


def test_no_se_arrastra_al_pasado(cliente):
    conn = db.connect()
    h = db.habits(conn)[0]["id"]
    hoy = habits.hoy()
    pon_slot(conn, h, hoy, "23:30")
    conn.close()

    r = mueve(cliente, h, hoy.isoformat(), hoy.isoformat(), "00:15")
    assert r.status_code == 409 and "already passed" in r.json()["why"]


def test_no_se_arrastra_mas_alla_del_horizonte(cliente):
    conn = db.connect()
    h = db.habits(conn)[0]["id"]
    manana = habits.hoy() + timedelta(days=1)
    pon_slot(conn, h, manana, "13:00")
    conn.close()

    lejos = habits.hoy() + timedelta(days=config.HABITS_HORIZON_DAYS + 5)
    r = mueve(cliente, h, manana.isoformat(), lejos.isoformat(), "13:00")
    assert r.status_code == 409 and "horizon" in r.json()["why"]


def test_arrastrar_un_bloque_que_ya_no_esta(cliente):
    conn = db.connect()
    h = db.habits(conn)[0]["id"]
    conn.close()
    manana = (habits.hoy() + timedelta(days=1)).isoformat()
    assert mueve(cliente, h, manana, manana, "13:00").status_code == 404


def test_el_calendario_da_identidad_a_cada_bloque(cliente):
    """Sin esto un bloque dibujado es un rectángulo de color y no hay nada que
    arrastrar. Y el atributo no puede ser la clase `bloque`, que ya existe."""
    conn = db.connect()
    h = db.habits(conn)[0]["id"]
    pon_slot(conn, h, habits.hoy() + timedelta(days=1), "13:00")
    conn.close()

    html = cliente.get("/").text
    assert f'data-bloque="{h}"' in html and "data-dia=" in html
    assert 'class="ev bloque' not in html, (
        "la clase `bloque` lleva un margen propio que descuadra la rejilla"
    )
    assert "data-fecha=" in html, "la columna dice a qué día lo estás llevando"
