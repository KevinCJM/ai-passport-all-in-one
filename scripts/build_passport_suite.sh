#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
RUNTIME="$HOME/.local/share/esp32-agent"
PROJECT="$ROOT/firmware/passport_suite"
if [[ "${1:-}" == connectivity ]]; then PROJECT="$ROOT/firmware/passport_connectivity"; fi
if [[ "${1:-}" == device ]]; then PROJECT="$ROOT/firmware/passport_device"; fi
# This machine's own ESP-IDF 6.1 install; elsewhere, run ESP-IDF 6.1's export.sh first.
if [[ -d "$RUNTIME/esp-idf-v6.1" ]]; then
  export IDF_PATH="$RUNTIME/esp-idf-v6.1"
  export IDF_TOOLS_PATH="$RUNTIME/idf-tools"
  export IDF_PYTHON_ENV_PATH="$IDF_TOOLS_PATH/python_env/idf6.1_py3.12_env"
  export ESP_IDF_VERSION=6.1
  export ESP_ROM_ELF_DIR="$IDF_TOOLS_PATH/tools/esp-rom-elfs/20241011"
  export PATH="$IDF_PYTHON_ENV_PATH/bin:$IDF_TOOLS_PATH/tools/riscv32-esp-elf/esp-15.2.0_20251204/riscv32-esp-elf/bin:/opt/homebrew/bin:/opt/homebrew/sbin:$PATH"
fi
# Every component is local (components/, deps/): no registry lookups.
export IDF_COMPONENT_CHECK_NEW_VERSION=0 IDF_COMPONENT_MANAGER=0
[[ -n "${IDF_PATH:-}" ]] || { echo "ESP-IDF 6.1 not found: source its export.sh first" >&2; exit 1; }
[[ -d "$ROOT/deps/lvgl__lvgl" ]] || bash "$ROOT/scripts/fetch_deps.sh"

if [[ "${1:-}" == connectivity || "${1:-}" == device ]]; then
  HELPER="$ROOT/experiments/passport-connectivity-tools/bin/passport-dictation"
  mkdir -p "${HELPER%/*}"
  if [[ -f "$ROOT/scripts/mac_dictation_bridge.cpp" && ( ! -x "$HELPER" || "$ROOT/scripts/mac_dictation_bridge.cpp" -nt "$HELPER" ) ]]; then
    /usr/bin/clang++ -std=c++20 "$ROOT/scripts/mac_dictation_bridge.cpp" -framework CoreFoundation -framework ApplicationServices -o "$HELPER"
  fi
  PPP_HELPER="$ROOT/experiments/passport-connectivity-tools/bin/passport-ppp"
  if [[ -f "$ROOT/scripts/passport_ppp_gateway.cpp" && ( ! -x "$PPP_HELPER" || "$ROOT/scripts/passport_ppp_gateway.cpp" -nt "$PPP_HELPER" ) ]]; then
    /usr/bin/clang++ -std=c++20 -Wall -Wextra "$ROOT/scripts/passport_ppp_gateway.cpp" -I/opt/homebrew/include -L/opt/homebrew/lib -lslirp -o "$PPP_HELPER"
  fi
fi

cd "$PROJECT"
FONT_PYTHON="$HOME/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3"
[[ -x "$FONT_PYTHON" ]] || FONT_PYTHON=python3
# The generated fonts are committed: without Pillow the build uses them as they are.
if "$FONT_PYTHON" -c "import PIL" 2>/dev/null; then "$FONT_PYTHON" "$ROOT/scripts/generate_passport_font.py"; else echo "Pillow missing: using the committed fonts"; fi
# SIM_ENGLISH=1: the simulator in English, built apart in build-en (scripts/test_passport_menu_sim.py --english).
BUILD_DIR=build;BUILD_ARGS=()
if [[ "${SIM_ENGLISH:-}" == 1 ]]; then BUILD_DIR=build-en;BUILD_ARGS=(-B build-en -DPASSPORT_SIM_ENGLISH=1); fi
# DEFAULT_ENGLISH=1 ... device: the overseas firmware, English by default, also apart in build-en.
if [[ "${DEFAULT_ENGLISH:-}" == 1 && "${1:-}" == device ]]; then BUILD_DIR=build-en;BUILD_ARGS=(-B build-en -DPASSPORT_DEFAULT_ENGLISH=1); fi
python "$IDF_PATH/tools/idf.py" ${BUILD_ARGS[@]+"${BUILD_ARGS[@]}"} -DIDF_TARGET=esp32c3 build
python "$IDF_PATH/tools/idf.py" ${BUILD_ARGS[@]+"${BUILD_ARGS[@]}"} merge-bin -o merged_flash.bin
BUILD_DIR="$BUILD_DIR" python - <<'PY'
import json, os
from pathlib import Path
c = json.loads(Path(os.environ['BUILD_DIR'],'config/sdkconfig.json').read_text())
assert c['IDF_TARGET'] == 'esp32c3'
assert c['ESPTOOLPY_FLASHSIZE'] == '8MB' and not c.get('SPIRAM')
assert c['ESP_WIFI_ENABLED']
assert not c.get('COMPILER_CXX_EXCEPTIONS') and not c.get('COMPILER_CXX_RTTI')
name = json.loads(Path(os.environ['BUILD_DIR'],'project_description.json').read_text())['project_name']
assert Path(os.environ['BUILD_DIR'], name + '.bin').stat().st_size <= (0x400000 if name=='passport_device' else 0x340000)
# merged_flash.bin is the community's image, written from 0 over whatever is there: it must end before cardid, 电子书's
# window and the settings (partitions.csv), so that 安装 there updates a badge without clearing it.
if name=='passport_device': assert Path(os.environ['BUILD_DIR'],'merged_flash.bin').stat().st_size <= 0x410000
print('SUITE_BUILD_OK C++ C3 8MB PSRAM=0 physical_build='+str(name=='passport_device'))
PY
