"""
El dashboard y el reloj.

Un solo proceso: sirve la interfaz en 127.0.0.1:8765 y corre el ciclo de
sincronización cada pocos minutos en un hilo de fondo.
"""

import os
import subprocess
import threading
from datetime import date, timedelta
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import config, db, engine, google_cal, habits, updates

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

# Un solo ciclo a la vez. Si un ciclo se demora más que el intervalo, el
# siguiente se salta en vez de pisarlo.
_cycle_lock = threading.Lock()
_last_summary: dict = {}


def cycle_job(force_full: bool = False):
    global _last_summary
    if not _cycle_lock.acquire(blocking=False):
        return {"saltado": "ya había un ciclo corriendo"}
    conn = db.connect()
    try:
        _last_summary = engine.run_cycle(conn, force_full=force_full)
        return _last_summary
    finally:
        conn.close()
        _cycle_lock.release()


def update_job():
    """Mira si publicaste una versión nueva. No instala nada: solo se entera."""
    conn = db.connect()
    try:
        return updates.revisar(conn, db)
    finally:
        conn.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = db.connect()
    # Dejar constancia de DESDE DÓNDE arrancó: el servicio de fondo corre sobre
    # una copia del código, así que esta línea es la forma de saber si estás
    # viendo la versión desplegada o la de tu carpeta de trabajo.
    db.log(conn, "arranque",
           f"listening on http://{config.DASHBOARD_HOST}:{config.DASHBOARD_PORT} "
           f"· code at {config.PROJECT_DIR}")
    conn.close()

    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        cycle_job,
        "interval",
        minutes=config.POLL_MINUTES,
        id="ciclo",
        max_instances=1,
        coalesce=True,
    )
    # Una vez al día basta: una versión nueva no es una urgencia, y preguntarle
    # a GitHub cada tres minutos sería pedir que nos limiten el acceso.
    scheduler.add_job(update_job, "interval", hours=24, id="versiones",
                      max_instances=1, coalesce=True)
    scheduler.start()
    # Un primer ciclo poco después de arrancar, sin bloquear el arranque.
    threading.Timer(5.0, cycle_job).start()
    # Y la primera mirada a las versiones más tarde todavía, para que el
    # arranque no gaste nada en algo que no es el trabajo de la herramienta.
    threading.Timer(25.0, update_job).start()
    try:
        yield
    finally:
        scheduler.shutdown(wait=False)


app = FastAPI(title="CalSync", lifespan=lifespan)


# --- Interfaz ----------------------------------------------------------------

# Cada formulario vuelve a la sección desde la que se envió. Sin esto, guardar
# un bloque te devolvía al principio del dashboard y tocaba volver a navegar.
def volver(seccion: str = "dashboard"):
    return RedirectResponse(f"/#{seccion}", status_code=303)


def frase_calendarios(n: int) -> str:
    """Cómo nombrar los calendarios conectados, sin asumir cuántos hay.

    La herramienta la va a usar gente con una cuenta y gente con cinco, así que
    el texto no puede decir «los tres calendarios». Tampoco basta con meter el
    número: «all 1 calendars» y «all 2 calendars» se leen a trompicones.
    """
    if n <= 1:
        return "your calendar"
    if n == 2:
        return "both calendars"
    return f"all {n} calendars"


def preferencia_reuniones(conn, meetings: Optional[int]) -> bool:
    """Si la casilla viene en la dirección, manda y se anota. Si no, se lee.

    Anotarla durante una lectura es impuro, y a cambio son dos líneas en vez de
    una ruta aparte. La precaución que lo hace seguro está en la plantilla: los
    enlaces de las flechas NO llevan este parámetro, así que no hay ninguna
    dirección navegable capaz de cambiar la preferencia sin que la toques.
    """
    if meetings is None:
        return bool(db.get_setting(conn, "show_meetings", True))
    db.set_setting(conn, "show_meetings", bool(meetings))
    return bool(meetings)


def contexto_semana(conn, week: int, meetings: Optional[int]) -> dict:
    return {
        "vista": habits.vista_semana(
            conn,
            # Se acota para que una dirección escrita a mano no pida el año 3000.
            offset=max(-52, min(52, week)),
            con_reuniones=preferencia_reuniones(conn, meetings),
        ),
        "horizonte": config.HABITS_HORIZON_DAYS,
    }


@app.get("/week")
def semana(request: Request, week: int = 0, meetings: Optional[int] = None):
    """Solo el calendario. Lo pide el dashboard al cambiar de semana, para no
    recargar la página entera y perder la posición del scroll."""
    conn = db.connect()
    try:
        return templates.TemplateResponse(
            request=request, name="_semana.html",
            context=contexto_semana(conn, week, meetings),
        )
    finally:
        conn.close()


@app.get("/")
def dashboard(request: Request, week: int = 0, meetings: Optional[int] = None):
    conn = db.connect()
    try:
        settings = db.all_settings(conn)
        accounts = db.accounts(conn, only_enabled=False)
        accounts_activas = [a for a in accounts if a["enabled"]]
        ops, skipped = engine.compute_plan(conn)
        ops_habitos, conflictos = habits.compute_plan(conn)
        counts = {
            "eventos": conn.execute(
                "SELECT COUNT(*) c FROM source_events WHERE is_mirror = 0"
            ).fetchone()["c"],
            "espejos": conn.execute("SELECT COUNT(*) c FROM mirrors").fetchone()["c"],
            "bloques": conn.execute("SELECT COUNT(*) c FROM habit_blocks").fetchone()["c"],
        }
        todas = ops + ops_habitos
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "accounts": accounts,
                "settings": settings,
                "last_cycle": settings.get("last_cycle"),
                "ops": todas[:60],
                "ops_total": len(todas),
                "skipped": skipped[:30],
                "skipped_total": len(skipped),
                "counts": counts,
                "habits": db.habits(conn),
                "papelera": settings.get("papelera"),
                "conflicts": conflictos,
                "ignorados": db.eventos_ignorados(conn),
                "descartados": db.choques_descartados(conn),
                **contexto_semana(conn, week, meetings),
                # El texto se adapta a cuántos calendarios hay conectados.
                "n_cal": len(accounts_activas),
                "cal_frase": frase_calendarios(len(accounts_activas)),
                "log": db.recent_log(conn, 60),
                "credentials_ok": config.CREDENTIALS_FILE.exists(),
                "version": updates.instalada(),
                # None mientras no haya nada que contar, que es casi siempre.
                "update": settings.get("update_available"),
                "poll": config.POLL_MINUTES,
                "dias": habits.DIAS_CORTOS,
                "opciones_duracion": habits.opciones_duracion,
                "opciones_hora": habits.opciones_hora,
                "colores": config.COLORES,
                "colores_hex": config.COLOR_HEX,
                "px_hora": config.PX_HORA,
                "a_local": db.a_local,
                "acciones": config.LOG_LABELS,
                # El desplegable de cada bloque muestra la cuenta que le toca
                # de verdad, incluso si nunca se guardó explícitamente.
                "origen_de": lambda h: db.cuenta_origen(conn, h),
                "describe": engine.describe,
            },
        )
    finally:
        conn.close()


@app.post("/connect")
def conectar(label: str = Form("")):
    """Abre el navegador para autorizar una cuenta. Bloquea hasta terminar."""
    conn = db.connect()
    try:
        google_cal.authorize(conn, label)
    except Exception as e:  # noqa: BLE001
        db.log(conn, "error_conexion", str(e), "error")
    finally:
        conn.close()
    return volver("accounts")


@app.post("/account/{account_id}/disconnect")
def desconectar(account_id: int):
    conn = db.connect()
    try:
        acct = db.account(conn, account_id)
        conn.execute("UPDATE accounts SET enabled = 0 WHERE id = ?", (account_id,))
        conn.execute("DELETE FROM source_events WHERE account_id = ?", (account_id,))
        # Y la contabilidad de lo que CalSync había escrito ALLÍ.
        #
        # Sin esto, el plan sigue pidiendo borrar esos eventos en cada ciclo, y
        # como la cuenta está apagada el aplicador los salta en silencio: el
        # trabajo pendiente nunca baja de cientos de operaciones y «Waiting to
        # be applied» no vuelve a quedar vacío jamás.
        #
        # Lo que ya está escrito en ese calendario se queda ahí: desconectar no
        # habla con Google, a propósito, porque a veces se desconecta una cuenta
        # precisamente porque ya no responde. Si algún día la reconectas, la
        # lectura completa los encontrará marcados y sin dueño, y el barrido de
        # huérfanos que ya existe se encarga.
        conn.execute("DELETE FROM mirrors WHERE source_account_id = ? OR target_account_id = ?",
                     (account_id, account_id))
        conn.execute("DELETE FROM habit_blocks WHERE account_id = ?", (account_id,))
        conn.commit()
        db.log(conn, "cuenta_desconectada", acct["email"] if acct else account_id, "warn")
    finally:
        conn.close()
    return volver("accounts")


@app.post("/settings/mode")
def ajustar_modo(simulation: str = Form("")):
    """Solo el modo, desde la píldora de la cabecera.

    Ruta propia y no la de General a propósito: aquella reconstruye el
    diccionario de reglas entero con lo que venga del formulario, así que un
    envío parcial desde aquí te borraría los tags, las palabras clave y la
    regla de eventos largos sin decir nada.
    """
    conn = db.connect()
    try:
        db.set_setting(conn, "simulation", simulation == "on")
        db.log(conn, "modo_cambiado", "dry run" if simulation == "on" else "live", "warn")
    finally:
        conn.close()
    return volver("dashboard")


@app.post("/account/{account_id}/rename")
def renombrar_cuenta(account_id: int, label: str = Form("")):
    """El nombre corto de una cuenta.

    No es solo una etiqueta: un espejo «Busy only» se titula literalmente
    «Busy (Ruca)», así que renombrar cambia el título de todos los que nacen de
    esta cuenta. El plan lo nota por el hash y el siguiente ciclo los actualiza
    en Google. El aviso está en la propia pantalla.
    """
    nombre = (label or "").strip()[:40]
    conn = db.connect()
    try:
        if nombre:
            anterior = db.account(conn, account_id)
            conn.execute("UPDATE accounts SET label = ? WHERE id = ?", (nombre, account_id))
            conn.commit()
            db.log(conn, "cuenta_renombrada",
                   f"{anterior['label'] if anterior else account_id} → {nombre}")
    finally:
        conn.close()
    return volver("accounts")


@app.post("/shutdown")
def apagar(confirmacion: str = Form("")):
    """Apaga CalSync desde la propia herramienta.

    Lo mismo que la opción 2 del autostart.command. Se quita el servicio del
    arranque y luego el proceso se va; no se borra ni un dato.

    El orden importa: `launchctl bootout` mata este mismo proceso, así que si
    se llamara aquí mismo la respuesta no llegaría nunca al navegador y verías
    una página de error en lugar de una despedida. Por eso se responde primero
    y el apagado ocurre un segundo después, desde otro hilo.
    """
    if confirmacion.strip().upper() != "APAGAR":
        return volver("danger")

    conn = db.connect()
    try:
        db.log(conn, "apagado", "turned off from the dashboard", "warn")
    finally:
        conn.close()
    threading.Timer(1.0, _apagar_de_verdad).start()
    return volver("danger")


def _apagar_de_verdad():
    """Quita el servicio del arranque y termina el proceso.

    Si CalSync se arrancó a mano con start.command no hay servicio que quitar:
    `launchctl` falla, se ignora, y el proceso se va igual, que es lo que pediste.
    """
    plist = Path.home() / "Library/LaunchAgents/com.calsync.agent.plist"
    try:
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/com.calsync.agent"],
                       capture_output=True, timeout=10)
    except Exception:  # noqa: BLE001 — apagar nunca puede quedarse colgado
        pass
    try:
        plist.unlink()
    except OSError:
        pass
    os._exit(0)


@app.post("/update")
def actualizar(request: Request):
    """Instala la versión publicada y vuelve a levantar el servicio.

    No hay una segunda copia de la lógica de instalación: esto vuelve a correr
    el mismo `install.sh` con el que CalSync se instaló. El instalador se
    encuentra las credenciales ya en su sitio, entiende que esto es una
    actualización y se salta lo que no hace falta repetir. Dos caminos
    distintos para instalar y para actualizar habrían divergido, y el segundo
    solo se prueba el día que hace falta.
    """
    conn = db.connect()
    try:
        db.log(conn, "actualizando",
               f"updating from {updates.instalada()}", "warn")
    finally:
        conn.close()
    threading.Timer(1.0, _actualizar_de_verdad).start()
    return templates.TemplateResponse(
        request=request, name="actualizando.html",
        context={"registro": config.APP_DIR / "update.log"},
    )


def _actualizar_de_verdad():
    """Lanza el instalador y lo deja suelto.

    `start_new_session` no es un adorno: el instalador da de baja este mismo
    servicio con `launchctl bootout`, y launchd se lleva por delante a todo
    proceso que quede en la sesión del que dio de baja. Sin esa separación la
    actualización se mataría a sí misma a mitad de camino, con el código ya
    reemplazado y el servicio sin levantar.
    """
    config.APP_DIR.mkdir(parents=True, exist_ok=True)
    registro = open(config.APP_DIR / "update.log", "ab")  # noqa: SIM115
    try:
        subprocess.Popen(  # noqa: S603
            ["/bin/bash", "-c", f"curl -fsSL {updates.INSTALADOR} | bash"],
            stdout=registro, stderr=registro, stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as e:  # noqa: BLE001
        registro.write(f"no se pudo lanzar el instalador: {e}\n".encode())
        registro.close()


@app.post("/settings/general")
async def ajustes_generales(request: Request):
    """Modo y qué eventos NO bloquean tiempo."""
    form = await request.form()
    conn = db.connect()
    try:
        settings = db.all_settings(conn)
        db.set_setting(conn, "simulation", form.get("simulation") == "on")

        reglas = dict(settings["rules"])
        for flag in ("skip_transparent", "skip_all_day", "skip_declined",
                     "skip_needs_action", "skip_long"):
            reglas[flag] = form.get(flag) == "on"
        # Un número de horas vacío, con letras o fuera de rango no puede dejar
        # el ajuste en un estado que el motor no sepa leer: se vuelve al valor
        # que ya estaba guardado.
        try:
            horas = int(form.get("long_hours") or 0)
        except ValueError:
            horas = 0
        reglas["long_hours"] = horas if 1 <= horas <= 24 else settings["rules"]["long_hours"]
        reglas["skip_tags"] = [
            t.strip() for t in (form.get("skip_tags") or "").split(",") if t.strip()
        ]
        reglas["skip_keywords"] = [
            k.strip() for k in (form.get("skip_keywords") or "").split(",") if k.strip()
        ]
        db.set_setting(conn, "rules", reglas)
        db.log(conn, "ajustes_guardados", "general")
    finally:
        conn.close()
    return volver("general")


@app.post("/settings/sharing")
async def ajustes_compartir(request: Request):
    """Qué revela cada calendario a los otros, y qué leen los demás."""
    form = await request.form()
    conn = db.connect()
    try:
        db.set_setting(conn, "busy_word", (form.get("busy_word") or "Busy").strip() or "Busy")
        db.set_setting(conn, "mirror_color", (form.get("mirror_color") or "").strip())
        db.set_setting(conn, "mirror_note", (form.get("mirror_note") or "").strip())
        db.set_setting(conn, "habit_note", (form.get("habit_note") or "").strip())

        ids = [str(a["id"]) for a in db.accounts(conn)]
        pares, detalle = {}, {}
        for src in ids:
            for tgt in ids:
                if src == tgt:
                    continue
                pares[f"{src}|{tgt}"] = form.get(f"pair_{src}_{tgt}") == "on"
                detalle[f"{src}|{tgt}"] = {
                    "mode": form.get(f"mode_{src}_{tgt}") or "busy",
                    "label": (form.get(f"label_{src}_{tgt}") or "").strip(),
                    "share": form.get(f"share_{src}_{tgt}") == "on",
                }
        db.set_setting(conn, "pairs", pares)
        db.set_setting(conn, "detail_pairs", detalle)
        db.log(conn, "ajustes_guardados", "sharing")
    finally:
        conn.close()
    return volver("sharing")


@app.post("/block/{habit_id}")
async def guardar_habito(habit_id: int, request: Request):
    """Guarda UN bloque. Los demás no se tocan.

    Antes se guardaban los seis de una vez y se borraban todas las posiciones
    ya decididas, así que cambiarle la ventana al almuerzo también reubicaba el
    ejercicio sin que nadie lo pidiera. Ahora solo se reabre la decisión del
    bloque que cambió.
    """
    form = await request.form()
    conn = db.connect()
    try:
        habito = conn.execute(
            "SELECT * FROM habits WHERE id = ?", (habit_id,)).fetchone()
        if habito is None:
            return volver("blocks")

        dias = ",".join(str(n) for n in range(7) if form.get(f"day_{n}") == "on")
        tipo = form.get("kind") or "flexible"
        ideal = max(15, int(form.get("ideal") or habito["ideal_minutes"]))
        # Un bloque de hora fija no se recorta: su mínimo ES su duración.
        minimo = ideal if tipo == "fixed" else max(15, int(form.get("min") or ideal))

        conn.execute(
            "UPDATE habits SET name = ?, enabled = ?, kind = ?, ideal_minutes = ?, "
            "min_minutes = ?, window_start = ?, window_end = ?, preferred_start = ?, "
            "days = ?, per_week = ?, share = ?, color_id = ?, home_account_id = ?, "
            "cleanup_past = ? WHERE id = ?",
            (
                (form.get("name") or habito["name"]).strip(),
                1 if form.get("enabled") == "on" else 0,
                tipo,
                ideal,
                min(minimo, ideal),   # el mínimo nunca puede pasar del ideal
                form.get("w0") or habito["window_start"],
                form.get("w1") or habito["window_end"],
                (form.get("pref") or "").strip() or None,
                dias or habito["days"],
                int(form.get("per_week") or 0),
                1 if form.get("share") == "on" else 0,
                (form.get("color") or "").strip(),
                int(form.get("home")) if (form.get("home") or "").isdigit() else None,
                1 if form.get("cleanup") == "on" else 0,
                habit_id,
            ),
        )
        # Cambió su regla: se vuelven a decidir SUS posiciones, y se olvidan los
        # días que habías borrado a mano de ESTE bloque (la regla nueva manda).
        conn.execute("DELETE FROM habit_skips WHERE habit_id = ?", (habit_id,))
        conn.execute("DELETE FROM habit_slots WHERE habit_id = ?", (habit_id,))
        conn.commit()
        db.log(conn, "habitos_guardados", habito["name"])
    finally:
        conn.close()
    return volver("blocks")


CAMPOS_HABITO = (
    "name", "enabled", "kind", "ideal_minutes", "min_minutes", "window_start",
    "window_end", "preferred_start", "days", "per_week", "share", "priority",
)


@app.post("/block/{habit_id}/delete")
def eliminar_habito(habit_id: int):
    """Borra un bloque de un solo clic, guardando una copia para deshacer.

    Un clic sin red de seguridad sería una trampa: borrar un hábito también
    borra sus eventos de los tres calendarios.
    """
    conn = db.connect()
    try:
        fila = conn.execute("SELECT * FROM habits WHERE id = ?", (habit_id,)).fetchone()
        if fila is not None:
            db.set_setting(conn, "papelera", {c: fila[c] for c in CAMPOS_HABITO})
            conn.execute("DELETE FROM habits WHERE id = ?", (habit_id,))
            conn.execute("DELETE FROM habit_slots WHERE habit_id = ?", (habit_id,))
            conn.commit()
            db.log(conn, "habito_borrado", fila["name"], "warn")
    finally:
        conn.close()
    return volver("blocks")


@app.post("/events/ignore")
async def ignorar_evento(request: Request):
    """Este evento deja de existir para CalSync.

    No llama a `compute_plan` para comprobar nada: solo escribe y vuelve. La
    página siguiente recalcula sola, y `compute_plan` escribe en la base —
    usarla para mirar es la forma de corromper el estado sin darse cuenta.
    """
    form = await request.form()
    conn = db.connect()
    try:
        db.ignorar_evento(
            conn,
            int(form["account_id"]), form["event_id"],
            form.get("summary") or "(no title)", form.get("account") or "",
            form.get("start_utc") or None,
        )
        db.log(conn, "evento_ignorado",
               f'{form.get("summary")} · {form.get("account")}', "warn")
    finally:
        conn.close()
    return volver("dashboard")


@app.post("/events/unignore")
async def dejar_de_ignorar(request: Request):
    form = await request.form()
    conn = db.connect()
    try:
        db.dejar_de_ignorar(conn, int(form["account_id"]), form["event_id"])
        db.log(conn, "evento_recuperado", form.get("summary") or "")
    finally:
        conn.close()
    return volver("dashboard")


@app.post("/overlaps/dismiss")
async def descartar_choque(request: Request):
    """«Ya lo vi». Esconde la fila y no toca nada más.

    A diferencia de ignorar, esto no cambia una sola cosa de lo que CalSync
    escribe en Google: las dos reuniones siguen ocupando su tiempo.
    """
    form = await request.form()
    par = ((int(form["a_account"]), form["a_event"]),
           (int(form["b_account"]), form["b_event"]))
    conn = db.connect()
    try:
        db.descartar_choque(conn, par, form.get("a_title") or "", form.get("b_title") or "")
    finally:
        conn.close()
    return volver("dashboard")


@app.post("/overlaps/undismiss")
async def recuperar_choque(request: Request):
    form = await request.form()
    par = ((int(form["a_account"]), form["a_event"]),
           (int(form["b_account"]), form["b_event"]))
    conn = db.connect()
    try:
        db.recuperar_choque(conn, par)
    finally:
        conn.close()
    return volver("dashboard")


# `/blocks/move` y no `/block/move`: `/block/{habit_id}` ya existe y se queda
# con cualquier cosa que venga detrás de `/block/`, así que «move» le llegaba
# como id y FastAPI respondía 422 sin que nada tocara la base.
@app.post("/blocks/move")
async def mover_bloque(request: Request):
    """Arrastrar un bloque en el calendario del dashboard.

    Produce el MISMO estado que mover el bloque desde Google: la hora nueva en
    `habit_slots` con `by_hand = 1`. El resto —empujarlo a las tres cuentas— ya
    lo hace el ciclo, sin código nuevo.

    Las reglas se comprueban aquí y no solo en el navegador. El navegador pinta
    de rojo lo que no vale para que lo sepas antes de soltar, pero eso es una
    cortesía: la verdad se decide donde está la base.
    """
    form = await request.form()
    try:
        habit_id = int(form["habit_id"])
        dia_origen = date.fromisoformat(form["day"])
        dia_destino = date.fromisoformat(form["to_day"])
        inicio = habits.local(dia_destino, habits.hhmm(form["start"]))
    except (KeyError, ValueError):
        return JSONResponse({"ok": False, "why": "That move did not make sense."}, 400)

    conn = db.connect()
    try:
        fila = conn.execute(
            "SELECT s.minutes, h.name FROM habit_slots s JOIN habits h ON h.id = s.habit_id "
            "WHERE s.habit_id = ? AND s.day = ?", (habit_id, dia_origen.isoformat())
        ).fetchone()
        if fila is None:
            return JSONResponse({"ok": False, "why": "That block is no longer there."}, 404)

        if inicio <= habits.ahora():
            return JSONResponse(
                {"ok": False, "why": "That time has already passed."}, 409)

        horizonte = habits.hoy() + timedelta(days=config.HABITS_HORIZON_DAYS)
        if not habits.hoy() <= dia_destino <= horizonte:
            return JSONResponse(
                {"ok": False, "why": "That day is outside the planned horizon."}, 409)

        if dia_destino != dia_origen and conn.execute(
            "SELECT 1 FROM habit_slots WHERE habit_id = ? AND day = ?",
            (habit_id, dia_destino.isoformat()),
        ).fetchone():
            # La garantía entera del arrastre está en esta rama: si el día de
            # destino ya tiene este bloque, no hay dónde ponerlo y no se borra
            # nada. Sin ella, cada movimiento entre días costaba un bloque.
            return JSONResponse(
                {"ok": False, "why": f'That day already has a "{fila["name"].strip()}".'}, 409)

        if dia_destino == dia_origen:
            conn.execute(
                "UPDATE habit_slots SET start_local = ?, by_hand = 1 "
                "WHERE habit_id = ? AND day = ?",
                (inicio.isoformat(), habit_id, dia_origen.isoformat()),
            )
        else:
            # Mover es sacarlo de donde estaba. Sin la marca de saltado, el
            # siguiente ciclo vuelve a llenar el día de origen y lo que hiciste
            # se lee como copiar, no como mover. Es esa FECHA, no ese día de la
            # semana: el lunes siguiente no se entera.
            conn.execute("DELETE FROM habit_slots WHERE habit_id = ? AND day = ?",
                         (habit_id, dia_origen.isoformat()))
            conn.execute("INSERT OR IGNORE INTO habit_skips (habit_id, day) VALUES (?, ?)",
                         (habit_id, dia_origen.isoformat()))
            conn.execute("DELETE FROM habit_skips WHERE habit_id = ? AND day = ?",
                         (habit_id, dia_destino.isoformat()))
            conn.execute(
                "INSERT INTO habit_slots (habit_id, day, start_local, minutes, by_hand) "
                "VALUES (?, ?, ?, ?, 1)",
                (habit_id, dia_destino.isoformat(), inicio.isoformat(), fila["minutes"]),
            )
        conn.commit()
        db.log(conn, "bloque_arrastrado",
               f'{fila["name"].strip()} → {dia_destino} {inicio:%H:%M}; '
               "pushing to the other accounts")
    finally:
        conn.close()
    return JSONResponse({"ok": True})


@app.post("/trash/restore")
def restaurar_habito():
    conn = db.connect()
    try:
        guardado = db.get_setting(conn, "papelera")
        if guardado:
            columnas = ", ".join(CAMPOS_HABITO)
            marcas = ", ".join("?" for _ in CAMPOS_HABITO)
            conn.execute(
                f"INSERT INTO habits ({columnas}, created_at) VALUES ({marcas}, ?)",
                tuple(guardado[c] for c in CAMPOS_HABITO) + (db.now_iso(),),
            )
            conn.commit()
            db.log(conn, "habito_restaurado", guardado["name"])
        db.set_setting(conn, "papelera", None)
    finally:
        conn.close()
    return volver("blocks")


@app.post("/trash/dismiss")
def descartar_papelera():
    conn = db.connect()
    try:
        db.set_setting(conn, "papelera", None)
    finally:
        conn.close()
    return volver("blocks")


@app.post("/blocks/new")
def nuevo_habito(nombre: str = Form("")):
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO habits (name, kind, ideal_minutes, min_minutes, window_start, "
            "window_end, days, per_week, share, priority, created_at, enabled) "
            "VALUES (?, 'flexible', 60, 30, '09:00', '18:00', '0,1,2,3,4', 0, 1, 50, ?, 0)",
            ((nombre or "Nuevo hábito").strip(), db.now_iso()),
        )
        conn.commit()
        db.log(conn, "habito_creado", nombre)
    finally:
        conn.close()
    return volver("blocks")


@app.post("/sync")
def sincronizar(full: str = Form("")):
    try:
        cycle_job(force_full=(full == "on"))
    except Exception as e:  # noqa: BLE001
        # Pulsar «Sync now» no puede devolverte una página de error del
        # servidor: no dice nada y deja la sensación de que se rompió todo.
        # El fallo va al log y vuelves al dashboard, que es donde se ve.
        conn = db.connect()
        try:
            db.log(conn, "error_ciclo", str(e)[:500], "error")
        finally:
            conn.close()
    return volver("dashboard")


@app.post("/wipe")
def limpiar(confirmacion: str = Form("")):
    """Limpieza total. Se hace con el reloj pausado.

    Sin pausar, el ciclo de fondo podía dispararse a mitad de la limpieza y
    empezar a crear lo mismo que se estaba borrando.
    """
    conn = db.connect()
    try:
        if confirmacion.strip().upper() != "BORRAR":
            db.log(conn, "limpieza_cancelada", "wrong confirmation word", "warn")
            return volver("danger")

        # El modo simulación queda encendido: al terminar, los calendarios están
        # vacíos de CalSync y nada se recrea hasta que tú lo decidas.
        db.set_setting(conn, "simulation", True)
        with _cycle_lock:
            engine.cleanup_all_mirrors(conn)
    finally:
        conn.close()
    return volver("danger")


@app.get("/api/status")
def estado():
    conn = db.connect()
    try:
        settings = db.all_settings(conn)
        ops, _ = engine.compute_plan(conn)
        return {
            "modo": "simulación" if settings["simulation"] else "activo",
            "cuentas": [
                {"email": a["email"], "label": a["label"],
                 "ultimo_sync": a["last_sync"], "error": a["last_error"]}
                for a in db.accounts(conn)
            ],
            "operaciones_pendientes": len(ops),
            "ultimo_ciclo": settings.get("last_cycle"),
        }
    finally:
        conn.close()


def main():
    import uvicorn

    uvicorn.run(
        app,
        host=config.DASHBOARD_HOST,
        port=config.DASHBOARD_PORT,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
