#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OS_NAME="$(uname -s)"
PLUGIN_NAME="computer-use"
CLIENT_MODE="auto"
PREFIX_DIR=""
BIN_DIR="${COMPUTER_USE_BIN_DIR:-$HOME/.local/bin}"
SKIP_SELFTEST=0
NO_DOWNLOAD=0

usage() {
  cat <<'USAGE'
Usage: ./install.sh [OPTIONS]

Options:
  --standalone              Install standalone MCP server and CLI launcher
  --client <MODE>           Target client: auto|standalone|claude|codex|cursor|gemini|antigravity|all
  --prefix <DIR>            Installation directory for server files and mcp_config.json
  --bin-dir <DIR>           Directory for the computer-use-mcp launcher (default: ~/.local/bin)
  --skip-selftest           Skip running --selftest after installation
  --no-download             Skip downloading optional tessdata_fast eng.traineddata
  -h, --help                Show this help message
USAGE
}

require_value() {
  local opt="$1"
  local val="${2:-}"
  if [[ -z "$val" || "$val" == -* ]]; then
    echo "Error: $opt requires a value." >&2
    usage >&2
    exit 1
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --client)
      require_value "$1" "${2:-}"
      CLIENT_MODE="$2"
      shift 2
      ;;
    --client=*)
      val="${1#*=}"
      require_value "--client" "$val"
      CLIENT_MODE="$val"
      shift
      ;;
    --standalone)
      CLIENT_MODE="standalone"
      shift
      ;;
    --prefix)
      require_value "$1" "${2:-}"
      PREFIX_DIR="$2"
      shift 2
      ;;
    --prefix=*)
      val="${1#*=}"
      require_value "--prefix" "$val"
      PREFIX_DIR="$val"
      shift
      ;;
    --bin-dir)
      require_value "$1" "${2:-}"
      BIN_DIR="$2"
      shift 2
      ;;
    --bin-dir=*)
      val="${1#*=}"
      require_value "--bin-dir" "$val"
      BIN_DIR="$val"
      shift
      ;;
    --skip-selftest)
      SKIP_SELFTEST=1
      shift
      ;;
    --no-download)
      NO_DOWNLOAD=1
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      echo "Error: Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

case "$CLIENT_MODE" in
  auto|standalone|claude|codex|cursor|gemini|antigravity|all)
    ;;
  *)
    echo "Error: Invalid --client mode: $CLIENT_MODE" >&2
    usage >&2
    exit 1
    ;;
esac

if [[ -n "$PREFIX_DIR" ]]; then
  TARGET_DIR="$PREFIX_DIR"
elif [[ -n "${ANTIGRAVITY_PLUGIN_DIR:-}" ]]; then
  TARGET_DIR="$ANTIGRAVITY_PLUGIN_DIR"
elif [[ "$CLIENT_MODE" == "antigravity" ]] || [[ "$CLIENT_MODE" == "auto" && -d "$HOME/.gemini/config/plugins" ]]; then
  TARGET_DIR="$HOME/.gemini/config/plugins/$PLUGIN_NAME"
else
  TARGET_DIR="${COMPUTER_USE_HOME:-$HOME/.local/share/$PLUGIN_NAME}"
fi

# Pick the best Python >= 3.10 interpreter
if [[ -z "${PYTHON_BIN:-}" ]]; then
  if [[ "$OS_NAME" == "Darwin" ]]; then
    for cand in "$(command -v python3 || true)" /opt/homebrew/bin/python3 /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3 /usr/bin/python3; do
      if [[ -n "$cand" && -x "$cand" ]]; then
        if "$cand" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null; then
          PYTHON_BIN="$cand"
          break
        fi
      fi
    done
  else
    # On Linux prefer /usr/bin/python3 when it has native GI/DBus/numpy bindings
    if [[ -x /usr/bin/python3 ]] && /usr/bin/python3 -c "import numpy" 2>/dev/null; then
      PYTHON_BIN="/usr/bin/python3"
    else
      PYTHON_BIN="$(command -v python3 || true)"
    fi
  fi
fi

if [[ -z "${PYTHON_BIN:-}" ]]; then
  echo "Error: Python 3.10+ not found in PATH." >&2
  if [[ "$OS_NAME" == "Darwin" ]]; then
    echo "Install with Homebrew: brew install python" >&2
  fi
  exit 1
fi

# Resolve pyenv/asdf/mise shims to real executable so GUI MCP hosts with minimal PATH can launch it
if [[ "$PYTHON_BIN" == *"/shims/"* ]]; then
  PYTHON_BIN="$("$PYTHON_BIN" -c 'import sys; print(sys.executable)')"
fi

if ! "$PYTHON_BIN" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null; then
  echo "Error: $PYTHON_BIN is older than Python 3.10." >&2
  exit 1
fi

echo "Using Python: $PYTHON_BIN ($OS_NAME)"
echo "Installing '$PLUGIN_NAME' ($CLIENT_MODE) -> $TARGET_DIR"
mkdir -p "$TARGET_DIR"/{assets,agents,rules,scripts,skills/computer-use}

# Portable realpath via Python (works on macOS 12+ and Linux)
REPO_REAL="$("$PYTHON_BIN" -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$REPO_DIR")"
TARGET_REAL="$("$PYTHON_BIN" -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$TARGET_DIR")"

if [[ "$REPO_REAL" != "$TARGET_REAL" ]]; then
  cp -f "$REPO_DIR/plugin.json" "$TARGET_DIR/plugin.json"
  cp -f "$REPO_DIR/README.md" "$TARGET_DIR/README.md"
  cp -f "$REPO_DIR/assets/logo.svg" "$TARGET_DIR/assets/logo.svg"
  cp -f "$REPO_DIR/agents/computer-use.md" "$TARGET_DIR/agents/computer-use.md"
  cp -f "$REPO_DIR/rules/AGENTS.md" "$TARGET_DIR/rules/AGENTS.md"
  cp -f "$REPO_DIR/skills/computer-use/SKILL.md" "$TARGET_DIR/skills/computer-use/SKILL.md"
  cp -f "$REPO_DIR"/scripts/*.py "$TARGET_DIR/scripts/"
  if [[ -f "$REPO_DIR/scripts/wl_bg_native.c" ]]; then
    cp -f "$REPO_DIR/scripts/wl_bg_native.c" "$TARGET_DIR/scripts/wl_bg_native.c"
  fi
  if [[ -d "$REPO_DIR/scripts/wl_proto" ]]; then
    mkdir -p "$TARGET_DIR/scripts/wl_proto"
    cp -f "$REPO_DIR"/scripts/wl_proto/* "$TARGET_DIR/scripts/wl_proto/"
  fi
fi
chmod +x "$TARGET_DIR/scripts/computer_use_mcp.py"
if [[ -f "$TARGET_DIR/scripts/bg_proxy.py" ]]; then
  chmod +x "$TARGET_DIR/scripts/bg_proxy.py"
fi

# Opportunistically compile native Wayland multi-seat + ext-image-copy-capture bridge on Linux
if [[ "$OS_NAME" == "Linux" ]] && [[ -f "$TARGET_DIR/scripts/wl_bg_native.c" ]] && [[ -d "$TARGET_DIR/scripts/wl_proto" ]] && command -v gcc >/dev/null 2>&1; then
  WL_SO="$TARGET_DIR/scripts/libagcu_wl.so"
  WL_PROTO="$TARGET_DIR/scripts/wl_proto"
  if gcc -O2 -fPIC -shared \
    "$TARGET_DIR/scripts/wl_bg_native.c" \
    "$WL_PROTO/ext-transient-seat-v1-protocol.c" \
    "$WL_PROTO/wlr-virtual-pointer-v1-protocol.c" \
    "$WL_PROTO/virtual-keyboard-v1-protocol.c" \
    "$WL_PROTO/ext-foreign-toplevel-list-v1-protocol.c" \
    "$WL_PROTO/ext-image-capture-source-v1-protocol.c" \
    "$WL_PROTO/ext-image-copy-capture-v1-protocol.c" \
    "-I$WL_PROTO" -lwayland-client -lxkbcommon -o "$WL_SO.tmp" 2>/dev/null; then
    mv -f "$WL_SO.tmp" "$WL_SO"
    echo "Built native Wayland background bridge: $WL_SO"
  else
    rm -f "$WL_SO.tmp"
  fi
fi

# Install 4 MB tessdata_fast eng.traineddata (~5x faster local OCR than 23 MB distro tessdata_best)
TESS_DST="$TARGET_DIR/assets/tessdata/eng.traineddata"
if [[ ! -f "$TESS_DST" ]]; then
  mkdir -p "$TARGET_DIR/assets/tessdata"
  if [[ -f "$REPO_DIR/assets/tessdata/eng.traineddata" ]]; then
    cp -f "$REPO_DIR/assets/tessdata/eng.traineddata" "$TESS_DST"
  elif [[ "$NO_DOWNLOAD" -eq 0 ]] && command -v curl >/dev/null 2>&1; then
    if curl -fsSL --max-time 8 "https://github.com/tesseract-ocr/tessdata_fast/raw/main/eng.traineddata" -o "$TESS_DST.tmp" 2>/dev/null; then
      mv -f "$TESS_DST.tmp" "$TESS_DST"
    else
      rm -f "$TESS_DST.tmp"
    fi
  fi
fi

mkdir -p "$BIN_DIR"
"$PYTHON_BIN" - "$PYTHON_BIN" "$TARGET_DIR" "$BIN_DIR" <<'PY'
import json, os, shlex, sys

py_bin, target, bin_dir = sys.argv[1], sys.argv[2], sys.argv[3]
server_py = os.path.join(target, "scripts", "computer_use_mcp.py")
cfg = {
    "mcpServers": {
        "computer-use": {
            "command": py_bin,
            "args": [server_py],
            "env": {"OMP_THREAD_LIMIT": "1"},
        }
    }
}
with open(os.path.join(target, "mcp_config.json"), "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")

launcher_path = os.path.join(bin_dir, "computer-use-mcp")
launcher_src = (
    "#!/usr/bin/env sh\n"
    "export OMP_THREAD_LIMIT=1\n"
    f"exec {shlex.quote(py_bin)} {shlex.quote(server_py)} \"$@\"\n"
)
with open(launcher_path, "w", encoding="utf-8", newline="\n") as f:
    f.write(launcher_src)
PY
chmod +x "$BIN_DIR/computer-use-mcp"

echo
if [[ "$OS_NAME" == "Darwin" ]]; then
  echo "Checking macOS dependencies..."
  if ! "$PYTHON_BIN" -c "import numpy" 2>/dev/null; then
    echo "Installing numpy..."
    if "$PYTHON_BIN" -c "import sys; raise SystemExit(0 if sys.prefix != sys.base_prefix else 1)" 2>/dev/null; then
      "$PYTHON_BIN" -m pip install numpy || { echo "Error: install numpy into $PYTHON_BIN" >&2; exit 1; }
    else
      "$PYTHON_BIN" -m pip install --user numpy >/dev/null 2>&1 \
        || "$PYTHON_BIN" -m pip install --break-system-packages --user numpy >/dev/null 2>&1 \
        || "$PYTHON_BIN" -m pip install numpy \
        || { echo "Error: could not install numpy. Install numpy into $PYTHON_BIN or run: brew install numpy" >&2; exit 1; }
    fi
  fi
  "$PYTHON_BIN" - "$TARGET_DIR/scripts" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from capture import TurboJpegEncoder
from macos_backend import _MacFrameworks
fw = _MacFrameworks.get()
print("  [OK] python module: numpy")
tj = TurboJpegEncoder()
print(f"  [{'OK' if tj.available else 'INFO'}] optional libturbojpeg (brew install jpeg-turbo): {'enabled' if tj.available else 'using built-in Apple ImageIO'}")
ax_ok = fw.accessibility_granted()
sr_ok = fw.screen_recording_granted()
print(f"  [{'OK' if ax_ok else 'WARN'}] macOS Accessibility permission: {'granted' if ax_ok else 'not yet granted'}")
print(f"  [{'OK' if sr_ok else 'WARN'}] macOS Screen Recording permission: {'granted' if sr_ok else 'not yet granted'}")
if not (ax_ok and sr_ok):
    print("         Grant access to your terminal / Antigravity app in:")
    print("           System Settings -> Privacy & Security -> Accessibility")
    print("           System Settings -> Privacy & Security -> Screen & System Audio Recording")
PY
else
  echo "Checking Linux dependencies..."
  "$PYTHON_BIN" -c '
import importlib.util, shutil
for mod in ("numpy", "cairo", "gi", "dbus"):
    tag = "OK" if importlib.util.find_spec(mod) is not None else "WARN"
    print(f"  [{tag}] python module: {mod}")
for bin_name in ("Xvfb", "xdotool"):
    tag = "OK" if shutil.which(bin_name) is not None else "INFO"
    print(f"  [{tag}] optional CLI (background mode): {bin_name}")
'

  echo
  echo "Checking /dev/uinput access..."
  ME="$(id -un)"
  if [[ -w /dev/uinput ]]; then
    echo "  [OK] /dev/uinput is writable by $ME (direct kernel input enabled)"
  else
    echo "  [WARN] /dev/uinput is not writable by $ME."
    echo "         For sub-millisecond direct input on Wayland/X11, run:"
    echo "           sudo usermod -aG input $ME"
    echo "           echo 'KERNEL==\"uinput\", GROUP=\"input\", MODE=\"0660\"' | sudo tee /etc/udev/rules.d/99-uinput.rules"
    echo "           sudo udevadm control --reload-rules && sudo udevadm trigger /dev/uinput"
  fi
fi

echo
if [[ "$SKIP_SELFTEST" -eq 1 ]]; then
  echo "Skipping selftest (--skip-selftest)."
elif [[ "$OS_NAME" == "Linux" && -z "${DISPLAY:-}" && -z "${WAYLAND_DISPLAY:-}" ]]; then
  echo "Skipping live selftest (headless Linux session: no DISPLAY or WAYLAND_DISPLAY)."
else
  echo "Running non-destructive selftest..."
  "$PYTHON_BIN" "$TARGET_DIR/scripts/computer_use_mcp.py" --selftest
fi

echo
echo "Installed standalone MCP launcher: $BIN_DIR/computer-use-mcp"
echo "  Gemini CLI  : gemini mcp add -s user computer-use $BIN_DIR/computer-use-mcp"
echo "  Claude Code : claude mcp add computer-use -- $BIN_DIR/computer-use-mcp"
echo "  Codex CLI   : codex mcp add computer-use -- $BIN_DIR/computer-use-mcp"
echo "  Antigravity : restart Antigravity if installed under ~/.gemini/config/plugins/"
