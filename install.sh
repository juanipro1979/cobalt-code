#!/bin/sh
# Cobalt - instalador para macOS, Linux y WSL.
#
# Con un solo comando:
#   curl -fsSL https://raw.githubusercontent.com/juanipro1979/cobalt-code/main/install | sh
#
# Desde una copia del código:
#   sh install.sh              instala o actualiza
#   sh install.sh --dev        instalación editable (ves tus cambios al instante)
#   sh install.sh --uninstall  desinstala (conserva ~/.cobalt: config, memoria y skills)
#
# Qué hace:
#   1. Busca Python 3.9+ y crea un entorno aislado en ~/.cobalt/venv (no toca tu Python del sistema).
#      Si falta el módulo venv (Debian/Ubuntu sin python3-venv), se arregla solo, sin sudo.
#   2. Instala Cobalt y deja los comandos cobalt y mi-code en ~/.local/bin (y lo agrega al PATH).
#   3. Crea ~/.cobalt/.env, ~/.cobalt/mcp.json y ~/.cobalt/skills si no existen.
#
# Variables opcionales: COBALT_HOME, COBALT_BIN_DIR, COBALT_REPO, COBALT_REF,
# COBALT_SOURCE (carpeta, .zip o URL de donde instalar) y COBALT_NO_PATH=1 (no tocar el PATH).
set -eu

REPO="${COBALT_REPO:-juanipro1979/cobalt-code}"
REF="${COBALT_REF:-main}"
PREFIX="${COBALT_HOME:-$HOME/.cobalt}"
BIN_DIR="${COBALT_BIN_DIR:-$HOME/.local/bin}"
VENV="$PREFIX/venv"
NAMES="cobalt mi-code"
TMP_DIR=""

if [ -t 1 ]; then
  C_BLUE="$(printf '\033[1;34m')"; C_CYAN="$(printf '\033[36m')"; C_GREEN="$(printf '\033[32m')"
  C_YELLOW="$(printf '\033[33m')"; C_RED="$(printf '\033[31m')"; C_DIM="$(printf '\033[2m')"; C_OFF="$(printf '\033[0m')"
else
  C_BLUE=""; C_CYAN=""; C_GREEN=""; C_YELLOW=""; C_RED=""; C_DIM=""; C_OFF=""
fi
blue() { printf '%s%s%s\n' "$C_BLUE" "$*" "$C_OFF"; }
step() { printf '%s  > %s%s\n' "$C_CYAN" "$*" "$C_OFF"; }
ok()   { printf '%s  ✓ %s%s\n' "$C_GREEN" "$*" "$C_OFF"; }
warn() { printf '%s  ! %s%s\n' "$C_YELLOW" "$*" "$C_OFF"; }
fail() { printf '%s  ✗ %s%s\n' "$C_RED" "$*" "$C_OFF" >&2; cleanup; exit 1; }
cleanup() { if [ -n "$TMP_DIR" ]; then rm -rf "$TMP_DIR"; fi; }

download() {  # download <url> <archivo>
  if command -v curl > /dev/null 2>&1; then
    curl -fsSL "$1" -o "$2"
  elif command -v wget > /dev/null 2>&1; then
    wget -qO "$2" "$1"
  else
    fail "Necesito curl o wget para descargar $1"
  fi
}

banner() {
  echo
  blue "   ______      __          ____ "
  blue "  / ____/___  / /_  ____ _/ / /_"
  blue ' / /   / __ \/ __ \/ __ `/ / __/'
  blue '/ /___/ /_/ / /_/ / /_/ / / /_  '
  blue '\____/\____/_.___/\__,_/_/\__/  '
  printf '%s  instalador de Cobalt%s\n\n' "$C_DIM" "$C_OFF"
}

find_python() {
  for candidate in python3 python python3.13 python3.12 python3.11 python3.10 python3.9; do
    if command -v "$candidate" > /dev/null 2>&1 && \
       "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' > /dev/null 2>&1; then
      echo "$candidate"
      return 0
    fi
  done
  return 1
}

python_hint() {
  case "$(uname -s)" in
    Darwin) echo "Instalalo con: brew install python  (o xcode-select --install)" ;;
    *)
      if command -v apt-get > /dev/null 2>&1; then echo "Instalalo con: sudo apt install python3"
      elif command -v dnf > /dev/null 2>&1; then echo "Instalalo con: sudo dnf install python3"
      elif command -v pacman > /dev/null 2>&1; then echo "Instalalo con: sudo pacman -S python"
      elif command -v apk > /dev/null 2>&1; then echo "Instalalo con: sudo apk add python3"
      else echo "Instalalo desde https://www.python.org/downloads/"
      fi ;;
  esac
}

venv_python() {
  if [ -x "$VENV/bin/python" ]; then echo "$VENV/bin/python"
  elif [ -x "$VENV/Scripts/python.exe" ]; then echo "$VENV/Scripts/python.exe"  # Git Bash en Windows
  else echo "$VENV/bin/python"
  fi
}

create_venv() {  # create_venv <python>
  if "$1" -m venv "$VENV" > /dev/null 2>&1; then
    return 0
  fi
  # Debian/Ubuntu sin python3-venv: entorno sin pip + get-pip.py oficial (no hace falta sudo).
  warn "Python no trae ensurepip (falta python3-venv): instalo pip en el entorno con get-pip.py"
  rm -rf "$VENV"
  "$1" -m venv --without-pip "$VENV" > /dev/null 2>&1 || return 1
  download "https://bootstrap.pypa.io/get-pip.py" "$TMP_DIR/get-pip.py" || return 1
  "$(venv_python)" "$TMP_DIR/get-pip.py" --quiet --disable-pip-version-check > /dev/null || return 1
}

add_to_path() {
  case ":$PATH:" in
    *":$BIN_DIR:"*) ok "$BIN_DIR ya está en el PATH"; return 0 ;;
  esac
  if [ "${COBALT_NO_PATH:-0}" = "1" ]; then
    warn "Agregá $BIN_DIR a tu PATH para usar cobalt."
    return 0
  fi
  line="export PATH=\"$BIN_DIR:\$PATH\""
  case "$(basename "${SHELL:-sh}")" in
    zsh) rc="${ZDOTDIR:-$HOME}/.zshrc" ;;
    bash) if [ "$(uname -s)" = "Darwin" ]; then rc="$HOME/.bash_profile"; else rc="$HOME/.bashrc"; fi ;;
    fish) rc="$HOME/.config/fish/conf.d/cobalt.fish"; line="set -gx PATH \"$BIN_DIR\" \$PATH" ;;
    *) rc="$HOME/.profile" ;;
  esac
  mkdir -p "$(dirname "$rc")"
  if ! grep -qsF "# cobalt" "$rc"; then
    printf '\n%s  # cobalt\n' "$line" >> "$rc"
    ok "Agregué $BIN_DIR al PATH en $rc"
  fi
  RELOAD_HINT="$rc"
}

main() {
  MODE="install"
  EDITABLE=0
  for arg in "$@"; do
    case "$arg" in
      --dev|-e) EDITABLE=1 ;;
      --uninstall) MODE="uninstall" ;;
      -h|--help) sed -n '2,19p' "$0" 2>/dev/null | sed 's/^# \{0,1\}//'; return 0 ;;
      *) fail "Opción desconocida: $arg (usá --help)" ;;
    esac
  done

  banner

  if [ "$MODE" = "uninstall" ]; then
    step "Desinstalando Cobalt de $PREFIX"
    rm -rf "$VENV"
    for name in $NAMES; do rm -f "$BIN_DIR/$name"; done
    ok "Listo. Se conservaron tu configuración, memoria y skills en $PREFIX (borralo a mano si querés)."
    return 0
  fi

  ROOT=""
  if [ -f "$0" ]; then
    dir="$(cd "$(dirname "$0")" && pwd)"
    if [ -f "$dir/pyproject.toml" ] && [ -d "$dir/cobalt_code" ]; then ROOT="$dir"; fi
  fi
  if [ -n "${COBALT_SOURCE:-}" ]; then SOURCE="$COBALT_SOURCE"
  elif [ -n "$ROOT" ]; then SOURCE="$ROOT"
  else SOURCE="https://github.com/$REPO/archive/refs/heads/$REF.zip"
  fi
  if [ "$EDITABLE" = "1" ] && [ -z "$ROOT" ]; then
    fail "--dev necesita correr install.sh desde una copia local del código."
  fi
  TMP_DIR="$(mktemp -d)"
  trap cleanup EXIT

  step "Buscando Python 3.9 o superior"
  PY="$(find_python)" || fail "No encontré Python 3.9+. $(python_hint)"
  ok "Python $("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])') ($PY)"

  mkdir -p "$PREFIX"
  VPY="$(venv_python)"
  if [ -x "$VPY" ] && "$VPY" -m pip --version > /dev/null 2>&1; then
    ok "Entorno virtual existente: $VENV"
  else
    rm -rf "$VENV"
    step "Creando entorno virtual en $VENV"
    create_venv "$PY" || fail "No pude crear el entorno virtual. En Debian/Ubuntu: sudo apt install python3-venv"
    VPY="$(venv_python)"
  fi

  step "Actualizando pip"
  "$VPY" -m pip install --quiet --disable-pip-version-check --upgrade pip || fail "Falló la actualización de pip."

  case "$SOURCE" in
    http://*|https://*)
      step "Descargando Cobalt desde $SOURCE"
      download "$SOURCE" "$TMP_DIR/cobalt-code.zip" || fail "No pude descargar $SOURCE"
      SOURCE="$TMP_DIR/cobalt-code.zip"
      ;;
  esac

  if [ "$EDITABLE" = "1" ]; then
    step "Instalando Cobalt en modo editable desde $SOURCE"
    "$VPY" -m pip install --quiet --disable-pip-version-check -e "$SOURCE" || fail "Falló la instalación."
  else
    step "Instalando Cobalt y sus dependencias"
    "$VPY" -m pip install --quiet --disable-pip-version-check --upgrade --force-reinstall --no-deps "$SOURCE" \
      || fail "Falló la instalación."
    "$VPY" -m pip install --quiet --disable-pip-version-check "$SOURCE" || fail "Falló la instalación de las dependencias."
  fi
  ok "Paquete instalado"

  step "Creando los comandos en $BIN_DIR"
  mkdir -p "$BIN_DIR"
  SCRIPTS="$(dirname "$VPY")"
  for name in $NAMES; do
    target="$SCRIPTS/$name"
    [ -e "$target" ] || target="$SCRIPTS/$name.exe"
    [ -e "$target" ] || fail "No se generó $SCRIPTS/$name"
    printf '#!/bin/sh\nexec "%s" "$@"\n' "$target" > "$BIN_DIR/$name"
    chmod +x "$BIN_DIR/$name"
  done
  ok "cobalt y mi-code listos"

  COBALT_HOME="$PREFIX" "$VPY" -m cobalt_code.firstrun | while IFS= read -r created; do ok "$created"; done

  RELOAD_HINT=""
  add_to_path

  echo
  blue "  Cobalt instalado."
  if [ -n "$RELOAD_HINT" ]; then
    echo "  Abrí una terminal nueva (o ejecutá: . $RELOAD_HINT) y escribí:  cobalt"
  else
    echo "  Escribí:  cobalt"
  fi
  printf '%s  Configurá tus API keys en: %s%s\n\n' "$C_DIM" "$PREFIX/.env" "$C_OFF"
}

main "$@"
