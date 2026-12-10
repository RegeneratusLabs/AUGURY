#!/bin/sh
# AUGURY — start the v3 narrator (llama.cpp server) on CPU.
#
# The projector for MiniCPM-V 4.7 is PROJECTOR_TYPE_MINICPMV4_7 (llama.cpp PR
# #29416, merged 2026-10-10). Older llama.cpp builds load the weights and then
# fail on the projector, so use release b12814 or newer.
#
# `--reasoning-format none` is not optional: without it the model's chat template
# keeps the answer in the reasoning channel and the web page renders an empty
# bubble.
#
# Environment overrides:
#   AUGURY_LLAMA_SERVER  path to llama-server
#   AUGURY_MODEL         default models/augury-3-vl/augury-3-vl-Q4_K_M.gguf
#   AUGURY_MMPROJ        default models/augury-3-vl/augury-3-vl-mmproj-f16.gguf
#   AUGURY_HOST          default 127.0.0.1
#   AUGURY_PORT          default 8091
#   AUGURY_CTX           default 8192
#   AUGURY_THREADS       default nproc-1
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(dirname -- "$SCRIPT_DIR")
cd "$ROOT"

HOST=${AUGURY_HOST:-127.0.0.1}
PORT=${AUGURY_PORT:-8091}
MODEL=${AUGURY_MODEL:-models/augury-3-vl/augury-3-vl-Q4_K_M.gguf}
MMPROJ=${AUGURY_MMPROJ:-models/augury-3-vl/augury-3-vl-mmproj-f16.gguf}
CTX=${AUGURY_CTX:-8192}

if [ -n "${AUGURY_THREADS:-}" ]; then
    THREADS=$AUGURY_THREADS
else
    CPUS=$(nproc 2>/dev/null || printf '2')
    THREADS=$((CPUS - 1))
    [ "$THREADS" -ge 1 ] || THREADS=1
fi

LLAMA=${AUGURY_LLAMA_SERVER:-}
if [ -z "$LLAMA" ]; then
    # Plain glob rather than `find -printf`: macOS ships BSD find, which has no
    # -printf, and the launcher must work there too. The glob sorts by name, so
    # the last match is the newest build.
    for candidate in models/llama-*/llama-server; do
        [ -x "$candidate" ] && LLAMA=$candidate
    done
fi
if [ -z "$LLAMA" ] && command -v llama-server >/dev/null 2>&1; then
    LLAMA=$(command -v llama-server)
fi
if [ -z "$LLAMA" ]; then
    cat >&2 <<'EOF'
No llama-server found.

AUGURY needs llama.cpp release b12814 or newer (PR #29416 added the MiniCPM-V
4.7 projector). Get one of these:

  download (Linux x86_64):
    curl -L -o /tmp/llama-b12814.tar.gz https://github.com/ggml-org/llama.cpp/releases/download/b12814/llama-b12814-bin-ubuntu-x64.tar.gz && mkdir -p models/llama-b12814 && tar xzf /tmp/llama-b12814.tar.gz -C models/llama-b12814 --strip-components=1 && chmod +x models/llama-b12814/llama-server

  build from source:
    git clone https://github.com/ggml-org/llama.cpp && cmake -B llama.cpp/build -S llama.cpp -DGGML_NATIVE=ON && cmake --build llama.cpp/build --target llama-server -j && export AUGURY_LLAMA_SERVER="$PWD/llama.cpp/build/bin/llama-server"

Then run this script again.
EOF
    exit 1
fi

if [ ! -f "$LLAMA" ] || [ ! -x "$LLAMA" ]; then
    printf 'Not an executable llama-server: %s\n' "$LLAMA" >&2
    exit 1
fi

if [ ! -f "$MODEL" ]; then
    printf 'Narrator weights not found: %s\nRun: python3 scripts/setup_augury.py\n' "$MODEL" >&2
    exit 1
fi
if [ ! -f "$MMPROJ" ]; then
    printf 'Vision projector not found: %s\nRun: python3 scripts/setup_augury.py\n' "$MMPROJ" >&2
    exit 1
fi

printf 'AUGURY narrator\n  server:    %s\n  model:     %s\n  projector: %s\n  listening: http://%s:%s (%s threads, ctx %s)\n' \
    "$LLAMA" "$MODEL" "$MMPROJ" "$HOST" "$PORT" "$THREADS" "$CTX" >&2

exec "$LLAMA" \
    -m "$MODEL" \
    --mmproj "$MMPROJ" \
    -c "$CTX" \
    -t "$THREADS" \
    --host "$HOST" \
    --port "$PORT" \
    --reasoning-format none
