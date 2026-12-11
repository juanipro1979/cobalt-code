#!/bin/sh
# Cobalt - installer for macOS, Linux and WSL.
#
# With a single command:
#   curl -fsSL https://raw.githubusercontent.com/juanipro1979/cobalt-code/main/install | sh
#
# From a copy of the source code:
#   sh install.sh              install or update
#   sh install.sh --dev        editable install (your changes apply right away)
#   sh install.sh --uninstall  uninstall (keeps ~/.cobalt: config, memory and skills)
#
# What it does:
#   1. Finds Python 3.9+ and creates an isolated environment in ~/.cobalt/venv (your system Python is untouched).
#      If the venv module is missing (Debian/Ubuntu without python3-venv), it works around it, no sudo needed.
#   2. Installs Cobalt and puts the cobalt, cobalt-code and mi-code commands in ~/.local/bin (added to PATH).
#   3. Creates ~/.cobalt/.env, ~/.cobalt/mcp.json and ~/.cobalt/skills if they do not exist.
#
# Optional variables: COBALT_HOME, COBALT_BIN_DIR, COBALT_REPO, COBALT_REF,
# COBALT_SOURCE (folder, .zip or URL to install from) and COBALT_NO_PATH=1 (leave PATH alone).
set -eu

REPO="${COBALT_REPO:-juanipro1979/cobalt-code}"
REF="${COBALT_REF:-main}"
PREFIX="${COBALT_HOME:-$HOME/.cobalt}"
BIN_DIR="${COBALT_BIN_DIR:-$HOME/.local/bin}"
VENV="$PREFIX/venv"
NAMES="cobalt cobalt-code mi-code"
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

download() {  # download <url> <file>
  if command -v curl > /dev/null 2>&1; then
    curl -fsSL "$1" -o "$2"
  elif command -v wget > /dev/null 2>&1; then
    wget -qO "$2" "$1"
  else
    fail "curl or wget is needed to download $1"
  fi
}

banner() {
  echo
  blue "   ______      __          ____ "
  blue "  / ____/___  / /_  ____ _/ / /_"
  blue ' / /   / __ \/ __ \/ __ `/ / __/'
  blue '/ /___/ /_/ / /_/ / /_/ / / /_  '
  blue '\____/\____/_.___/\__,_/_/\__/  '
  printf '%s  Cobalt installer%s\n\n' "$C_DIM" "$C_OFF"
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
    Darwin) echo "Install it with: brew install python  (or xcode-select --install)" ;;
    *)
      if command -v apt-get > /dev/null 2>&1; then echo "Install it with: sudo apt install python3"
      elif command -v dnf > /dev/null 2>&1; then echo "Install it with: sudo dnf install python3"
      elif command -v pacman > /dev/null 2>&1; then echo "Install it with: sudo pacman -S python"
      elif command -v apk > /dev/null 2>&1; then echo "Install it with: sudo apk add python3"
      else echo "Install it from https://www.python.org/downloads/"
      fi ;;
  esac
}

venv_python() {
  if [ -x "$VENV/bin/python" ]; then echo "$VENV/bin/python"
  elif [ -x "$VENV/Scripts/python.exe" ]; then echo "$VENV/Scripts/python.exe"  # Git Bash on Windows
  else echo "$VENV/bin/python"
  fi
}

create_venv() {  # create_venv <python>
  if "$1" -m venv "$VENV" > /dev/null 2>&1; then
    return 0
  fi
  # Debian/Ubuntu without python3-venv: environment without pip + the official get-pip.py (no sudo needed).
  warn "This Python has no ensurepip (python3-venv is missing): installing pip with get-pip.py"
  rm -rf "$VENV"
  "$1" -m venv --without-pip "$VENV" > /dev/null 2>&1 || return 1
  download "https://bootstrap.pypa.io/get-pip.py" "$TMP_DIR/get-pip.py" || return 1
  "$(venv_python)" "$TMP_DIR/get-pip.py" --quiet --disable-pip-version-check > /dev/null || return 1
}

add_to_path() {
  case ":$PATH:" in
    *":$BIN_DIR:"*) ok "$BIN_DIR is already in PATH"; return 0 ;;
  esac
  if [ "${COBALT_NO_PATH:-0}" = "1" ]; then
    warn "Add $BIN_DIR to your PATH to use cobalt."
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
    ok "Added $BIN_DIR to PATH in $rc"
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
      *) fail "Unknown option: $arg (see --help)" ;;
    esac
  done

  banner

  if [ "$MODE" = "uninstall" ]; then
    step "Uninstalling Cobalt from $PREFIX"
    rm -rf "$VENV"
    for name in $NAMES; do rm -f "$BIN_DIR/$name"; done
    ok "Done. Your configuration, memory and skills were kept in $PREFIX (delete it by hand if you want)."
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
    fail "--dev needs install.sh to run from a local copy of the source code."
  fi
  TMP_DIR="$(mktemp -d)"
  trap cleanup EXIT

  step "Looking for Python 3.9 or newer"
  PY="$(find_python)" || fail "Python 3.9+ was not found. $(python_hint)"
  ok "Python $("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])') ($PY)"

  mkdir -p "$PREFIX"
  VPY="$(venv_python)"
  if [ -x "$VPY" ] && "$VPY" -m pip --version > /dev/null 2>&1; then
    ok "Existing virtual environment: $VENV"
  else
    rm -rf "$VENV"
    step "Creating a virtual environment in $VENV"
    create_venv "$PY" || fail "Could not create the virtual environment. On Debian/Ubuntu: sudo apt install python3-venv"
    VPY="$(venv_python)"
  fi

  step "Updating pip"
  "$VPY" -m pip install --quiet --disable-pip-version-check --upgrade pip || fail "Updating pip failed."

  case "$SOURCE" in
    http://*|https://*)
      step "Downloading Cobalt from $SOURCE"
      download "$SOURCE" "$TMP_DIR/cobalt-code.zip" || fail "Could not download $SOURCE"
      SOURCE="$TMP_DIR/cobalt-code.zip"
      ;;
  esac

  if [ "$EDITABLE" = "1" ]; then
    step "Installing Cobalt in editable mode from $SOURCE"
    "$VPY" -m pip install --quiet --disable-pip-version-check -e "$SOURCE" || fail "The installation failed."
  else
    step "Installing Cobalt and its dependencies"
    "$VPY" -m pip install --quiet --disable-pip-version-check --upgrade --force-reinstall --no-deps "$SOURCE" \
      || fail "The installation failed."
    "$VPY" -m pip install --quiet --disable-pip-version-check "$SOURCE" || fail "Installing the dependencies failed."
  fi
  ok "Package installed"

  step "Creating the commands in $BIN_DIR"
  mkdir -p "$BIN_DIR"
  SCRIPTS="$(dirname "$VPY")"
  for name in $NAMES; do
    target="$SCRIPTS/$name"
    [ -e "$target" ] || target="$SCRIPTS/$name.exe"
    [ -e "$target" ] || fail "$SCRIPTS/$name was not generated"
    printf '#!/bin/sh\nexec "%s" "$@"\n' "$target" > "$BIN_DIR/$name"
    chmod +x "$BIN_DIR/$name"
  done
  ok "cobalt, cobalt-code and mi-code are ready"

  COBALT_HOME="$PREFIX" "$VPY" -m cobalt_code.firstrun | while IFS= read -r created; do ok "$created"; done

  RELOAD_HINT=""
  add_to_path

  echo
  blue "  Cobalt is installed."
  if [ -n "$RELOAD_HINT" ]; then
    echo "  Open a new terminal (or run: . $RELOAD_HINT) and type:  cobalt"
  else
    echo "  Type:  cobalt"
  fi
  printf '%s  Set your API keys in: %s%s\n\n' "$C_DIM" "$PREFIX/.env" "$C_OFF"
}

main "$@"
