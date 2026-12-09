#!/bin/bash
#
# CalSync installer.
#
#   curl -fsSL https://raw.githubusercontent.com/davidmercado-ruca/CalSync/main/install.sh | bash
#
# ───────────────────────────────────────────────────────────────────────────
# POR QUÉ SE INSTALA PEGANDO UNA LÍNEA Y NO DESCARGANDO UN ARCHIVO
#
# Desde macOS Sequoia, cualquier archivo ejecutable que llegue de internet sin
# la firma de un desarrollador de pago recibe un aviso que dice que Apple no
# pudo verificar que esté libre de malware, con «Move to Trash» de botón
# principal. Da igual el envoltorio: zip, dmg, app o script, todos pagan lo
# mismo, y el clic derecho → Abrir que lo esquivaba ya no existe.
#
# La marca de cuarentena la pone quien DESCARGA. Lo que baja `curl` nunca la
# recibe. Por eso este archivo se pega en una Terminal en vez de descargarse:
# no es una preferencia de estilo, es la única puerta que queda abierta sin
# pagar los 99 dólares al año del programa de Apple.
#
# POR QUÉ CREA UNA APP
#
# Para que esa Terminal sea la última. La CalSync.app que esto deja en
# Aplicaciones nace en el propio Mac, así que no lleva cuarentena y se abre con
# doble clic sin un solo aviso, ni la primera vez ni nunca.
#
# POR QUÉ EL CÓDIGO NO SE QUEDA DONDE LO BAJAS
#
# macOS protege ~/Documents, ~/Desktop y ~/Downloads. Tu Terminal puede leer
# ahí porque se lo permitiste una vez; un servicio de launchd arranca sin
# heredar ningún permiso y recibe «Operation not permitted» hasta en el propio
# intérprete de Python. Por eso el servicio corre desde ~/Library/Application
# Support/CalSync, que no está protegido. La alternativa sería dar Acceso Total
# al Disco a Python, que es un permiso desproporcionado: se lo estarías dando a
# CUALQUIER script que corra con ese intérprete.
#
# SIRVE PARA INSTALAR Y PARA ACTUALIZAR
#
# Es el mismo archivo en los dos casos, a propósito. Si ya hay credenciales en
# su sitio, esto es una actualización y se salta lo que no hace falta repetir.
# Dos caminos distintos habrían divergido, y el de actualizar solo se prueba el
# día que hace falta.
# ───────────────────────────────────────────────────────────────────────────

set -u

# Dónde se publica. Si el repositorio se muda, cambia esto y lo mismo arriba de
# calsync/updates.py.
REPO="davidmercado-ruca/CalSync"

TARGET="$HOME/Library/Application Support/CalSync"
DATA="$HOME/.calsync"
LABEL="com.calsync.agent"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"
PORT=8765
TMP=""

# Los Mac administrados por una empresa suelen tener /Applications cerrado a
# cal y canto. ~/Applications siempre se puede escribir y Launchpad lo muestra
# igual, así que no vale la pena pelearse por la carpeta de arriba.
if [ -w /Applications ]; then
  APP="/Applications/CalSync.app"
else
  APP="$HOME/Applications/CalSync.app"
fi

limpia() { [ -n "$TMP" ] && rm -rf "$TMP"; }
trap limpia EXIT

fallo() {
  echo
  echo "  ✗ $1"
  shift
  for linea in "$@"; do echo "    $linea"; done
  echo
  exit 1
}

echo
echo "  ──────────────────────────────────────────"
echo "    CalSync · installing"
echo "  ──────────────────────────────────────────"
echo

# --- Python ------------------------------------------------------------------
# macOS trae 3.9; si hay algo más nuevo instalado, mejor.
PY=""
for cand in python3.13 python3.12 python3.11 python3.10 python3.9 python3; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
      PY="$cand"; break
    fi
  fi
done
[ -n "$PY" ] || fallo "Python 3.9 or newer is not installed." \
  "Run this in Terminal, accept the install, then paste the line again:" \
  "" "    xcode-select --install"
echo "  ✓ $("$PY" --version 2>&1)"

# --- Credenciales -------------------------------------------------------------
# Si ya están puestas, esto es una actualización y no hay nada que buscar.
CREDS=""
if [ -f "$TARGET/credentials.json" ]; then
  CREDS="$TARGET/credentials.json"
  echo "  ✓ Already set up — this is an update"
else
  # Se busca donde la gente de verdad deja las descargas, y se acepta el nombre
  # que Google le pone al archivo por su cuenta, que nadie se acuerda de cambiar.
  for carpeta in "$HOME/Downloads" "$HOME/Desktop" "$HOME/Documents" "$PWD"; do
    [ -d "$carpeta" ] || continue
    hallado="$(ls -t "$carpeta"/credentials.json "$carpeta"/client_secret*.json \
               2>/dev/null | head -1)"
    if [ -n "$hallado" ]; then CREDS="$hallado"; break; fi
  done
  [ -n "$CREDS" ] || fallo "Could not find credentials.json." \
    "Download the credentials.json that was shared with you — it lands in your" \
    "Downloads folder — and then paste the same line again." \
    "" "Looked in: Downloads, Desktop, Documents."
  echo "  ✓ Found $(basename "$CREDS") in $(dirname "$CREDS" | sed "s|$HOME|~|")"
fi

# --- Parar lo que esté corriendo ----------------------------------------------
# Antes de tocar un solo archivo. Si no, la comprobación del puerto de más
# abajo tropieza justo con lo que estamos a punto de reemplazar, y `KeepAlive`
# levantaría el servicio viejo a mitad de la faena.
if [ -f "$PLIST" ]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || launchctl unload "$PLIST" 2>/dev/null
  for _ in $(seq 1 15); do
    lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1 || break
    sleep 1
  done
fi
if lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
  fallo "Something else is already using port $PORT." \
    "It is most likely CalSync running in another Terminal window." \
    "Close that window and paste the line again."
fi

# --- Bajar la versión publicada ------------------------------------------------
# La etiqueta de la última release, no lo último que haya en la rama. Así un
# commit a medias no llega a nadie hasta que se publica a propósito.
TAG="$(curl -fsSL -H 'Accept: application/vnd.github+json' \
        "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null \
        | sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)"
if [ -n "$TAG" ]; then
  ORIGEN="refs/tags/$TAG"
  # Las llaves no son adorno: el `…` que sigue es un carácter de varios
  # bytes, y el bash 3.2 que trae macOS se come el primero de esos bytes
  # dentro del nombre de la variable. Queda buscando un `TAG?` que no
  # existe y, con `set -u`, la instalación entera muere aquí.
  echo "  Downloading CalSync ${TAG}…"
else
  # Todavía no hay ninguna release publicada: se cae a la rama principal en vez
  # de dejar a alguien sin instalar por un paso que falta del otro lado.
  TAG="main"
  ORIGEN="refs/heads/main"
  echo "  Downloading CalSync (no release published yet — using main)…"
fi

TMP="$(mktemp -d)"
mkdir -p "$TMP/x"
curl -fsSL -o "$TMP/code.tgz" "https://codeload.github.com/$REPO/tar.gz/$ORIGEN" \
  || fallo "Could not download CalSync. Nothing was changed." \
           "Check that you are online, and that this address opens in a browser:" \
           "" "    https://github.com/$REPO"
tar -xzf "$TMP/code.tgz" -C "$TMP/x" \
  || fallo "The download arrived damaged. Nothing was changed." "Try again in a minute."

# El tarball de GitHub viene dentro de una carpeta cuyo nombre depende de la
# etiqueta. Se busca en vez de adivinarse: una etiqueta con una forma rara no
# puede ser motivo de que falle una instalación.
RAIZ="$(find "$TMP/x" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | head -1)"
[ -n "$RAIZ" ] && [ -d "$RAIZ/calsync" ] \
  || fallo "The download has an unexpected shape. Nothing was changed."

# --- Poner el código donde launchd puede leerlo --------------------------------
mkdir -p "$TARGET" "$DATA" "$HOME/Library/LaunchAgents" || fallo "Could not create the CalSync folder."
# Se borra primero para que un archivo que ya no existe arriba no sobreviva aquí.
rm -rf "$TARGET/calsync"
cp -R "$RAIZ/calsync" "$TARGET/calsync" || fallo "Could not copy the code."
cp -f "$RAIZ/requirements.txt" "$TARGET/" || fallo "Could not copy the code."
# `[vV]` y no `v`: la etiqueta la escribe una persona en github.com y tarde o
# temprano sale con mayúscula. Aquí no rompe nada, pero dejaría un número de
# versión con una V dentro en el Info.plist de la app, donde macOS espera
# cifras y puntos.
printf '%s\n' "${TAG#[vV]}" > "$TARGET/VERSION"
# En una actualización las credenciales YA están en su sitio y `$CREDS` apunta
# justo ahí: `cp` sobre sí mismo falla, y fallaba además en el peor momento,
# con el código ya reemplazado y el servicio todavía sin levantar.
if [ "$CREDS" != "$TARGET/credentials.json" ]; then
  cp -f "$CREDS" "$TARGET/credentials.json" || fallo "Could not copy credentials.json."
fi
chmod 600 "$TARGET/credentials.json"
echo "  ✓ Code in place"

# --- Dependencias --------------------------------------------------------------
# El entorno se rehace si el Python que lo creó ya no está: una actualización de
# macOS puede llevarse por delante el intérprete y dejar un venv que apunta a
# un archivo que no existe, y el error que da entonces no se parece en nada a
# la causa.
if [ ! -x "$TARGET/.venv/bin/python" ]; then
  rm -rf "$TARGET/.venv"
  echo "  Installing dependencies (about a minute)…"
  "$PY" -m venv "$TARGET/.venv" || fallo "Could not create the Python environment."
fi
"$TARGET/.venv/bin/python" -m pip install --quiet --upgrade pip >/dev/null 2>&1
"$TARGET/.venv/bin/python" -m pip install --quiet -r "$TARGET/requirements.txt" \
  || fallo "Could not install the dependencies." "Check that you are online and try again."

( cd "$TARGET" && ./.venv/bin/python -c "import calsync.app" ) 2>"$TMP/import.txt" \
  || fallo "The code does not load. The real error:" "$(sed 's/^/  /' "$TMP/import.txt" | tail -8)"
echo "  ✓ Dependencies ready"

# --- La app --------------------------------------------------------------------
# Tres archivos de texto dentro de una carpeta. Eso es una app de macOS cuando
# lo único que tiene que hacer es abrir una dirección.
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" \
  || fallo "Could not create CalSync.app in $(dirname "$APP")."

ICONO=""
if [ -f "$RAIZ/assets/CalSync.icns" ]; then
  cp -f "$RAIZ/assets/CalSync.icns" "$APP/Contents/Resources/CalSync.icns" && ICONO=1
fi

cat > "$APP/Contents/Info.plist" <<PLIST_END
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>CalSync</string>
  <key>CFBundleDisplayName</key><string>CalSync</string>
  <key>CFBundleIdentifier</key><string>com.calsync.launcher</string>
  <key>CFBundleExecutable</key><string>CalSync</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>${TAG#[vV]}</string>
  <key>CFBundleVersion</key><string>${TAG#[vV]}</string>$( [ -n "$ICONO" ] && printf '\n  <key>CFBundleIconFile</key><string>CalSync</string>' )
  <!-- No aparece en el Dock: abre el navegador y se va en un suspiro, y un
       icono rebotando para eso es ruido. En Launchpad y Finder sí está. -->
  <key>LSUIElement</key><true/>
</dict>
</plist>
PLIST_END

# Comillas en el heredoc: lo de dentro se escribe tal cual y se resuelve en el
# Mac de quien la abra, no aquí.
cat > "$APP/Contents/MacOS/CalSync" <<'APP_END'
#!/bin/bash
# Abre el dashboard de CalSync. Si el servicio no está vivo, lo levanta antes.
LABEL="com.calsync.agent"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
URL="http://127.0.0.1:8765"

vivo() { curl -s -o /dev/null --max-time 2 "$URL/"; }

if ! vivo; then
  if [ ! -f "$PLIST" ]; then
    osascript -e 'display alert "CalSync is not installed" message "Paste the install line your teammate sent you into Terminal again." as critical' >/dev/null 2>&1
    exit 1
  fi
  launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null \
    || launchctl load -w "$PLIST" 2>/dev/null
  # Un arranque en frío carga las librerías de Google sobre una base que pesa
  # megas y puede pasar del medio minuto. Rendirse antes de tiempo diría que
  # hay un error donde solo hay paciencia pendiente.
  for _ in $(seq 1 90); do
    vivo && break
    sleep 1
  done
fi

if vivo; then
  open "$URL"
else
  osascript -e 'display alert "CalSync did not start" message "The log is at ~/.calsync/errors.log" as critical' >/dev/null 2>&1
  exit 1
fi
APP_END
chmod +x "$APP/Contents/MacOS/CalSync"
# Finder cachea el icono por carpeta; tocarla lo obliga a mirar de nuevo.
touch "$APP" 2>/dev/null
echo "  ✓ CalSync added to your Applications"

# --- El servicio ----------------------------------------------------------------
cat > "$PLIST" <<PLIST_END
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$TARGET/.venv/bin/python</string>
    <string>-m</string>
    <string>calsync</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$TARGET</string>
  <!-- Arranca al iniciar sesión y vuelve solo si se cae. -->
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <!-- Prioridad de fondo: no le quita recursos a tu trabajo. -->
  <key>ProcessType</key>
  <string>Background</string>
  <key>StandardOutPath</key>
  <string>$DATA/out.log</string>
  <key>StandardErrorPath</key>
  <string>$DATA/errors.log</string>
</dict>
</plist>
PLIST_END

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null
launchctl bootstrap "$DOMAIN" "$PLIST" 2>/dev/null \
  || launchctl load -w "$PLIST" 2>/dev/null \
  || fallo "macOS refused to start CalSync automatically." "The log is at $DATA/errors.log"
echo "  ✓ It will now start every time you log in"
echo

# --- Esperar y abrir --------------------------------------------------------------
echo "    Opening the dashboard…"
for _ in $(seq 1 90); do
  if curl -s -o /dev/null --max-time 1 "http://127.0.0.1:$PORT/"; then
    open "http://127.0.0.1:$PORT" 2>/dev/null
    echo
    echo "  ✓ CalSync is running."
    echo
    echo "    You will not need the Terminal again. From now on, open CalSync"
    echo "    from Applications or Launchpad."
    echo
    exit 0
  fi
  sleep 1
done

# Que no haya contestado a tiempo y que esté roto son dos cosas muy distintas,
# y confundirlas manda a buscar un error que no existe.
if lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
  open "http://127.0.0.1:$PORT" 2>/dev/null
  echo
  echo "  ✓ CalSync is up — it just took longer than usual to answer."
  echo "    That happens on a cold start. Nothing is broken."
  echo
  exit 0
fi

echo
echo "  ✗ CalSync did not answer. The error is in:"
echo "    $DATA/errors.log"
echo
# Filtrado, no crudo. Los avisos de Python 3.9 y de LibreSSL salen en cada
# arranque y nunca son el problema; sin quitarlos, las veinte líneas que se
# imprimen aquí son ruido y el error de verdad queda fuera de la pantalla.
grep -v -e "FutureWarning" -e "NotOpenSSLWarning" -e "warnings.warn" \
        -e "was missed by" "$DATA/errors.log" 2>/dev/null \
  | tail -n 20 | sed 's/^/     /'
echo
exit 1
