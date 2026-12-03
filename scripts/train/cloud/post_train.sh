#!/usr/bin/env bash
# Runs unattended after training: wait -> merge -> GGUF+mmproj -> serve -> evals
set -uo pipefail
cd /workspace/augury
source /venv/main/bin/activate
export HF_TOKEN=$(cat /root/.hf_token) DOWNSAMPLE_MODE=4x HF_HUB_DISABLE_PROGRESS_BARS=1
ADAPTER=${1:-/workspace/runs/lora-1ep}
MERGED=/workspace/runs/merged
R=/workspace/runs
say() { echo "[post $(date +%H:%M:%S)] $*"; }

say "waiting for training to finish"
while pgrep -f train_sft.py >/dev/null; do sleep 60; done
say "training exited; adapter: $(ls -d $ADAPTER 2>/dev/null || echo MISSING)"
[ -d "$ADAPTER" ] || { say "ABORT: no adapter"; exit 1; }

say "merging adapter"
python scripts/train/cloud/merge_lora.py "$ADAPTER" "$MERGED" /root/models/minicpm-v-4.7-1b > $R/merge.log 2>&1 || { say "ABORT: merge failed"; tail -5 $R/merge.log; exit 1; }
say "merge ok"

if [ ! -x llama.cpp/build/bin/llama-server ]; then
  say "building llama.cpp"
  [ -d llama.cpp ] || git clone --depth 1 https://github.com/ggml-org/llama.cpp >> $R/build.log 2>&1
  python -m pip install -q -r llama.cpp/requirements.txt >> $R/build.log 2>&1
  cmake -S llama.cpp -B llama.cpp/build -DLLAMA_CURL=OFF -DGGML_NATIVE=ON >> $R/build.log 2>&1
  cmake --build llama.cpp/build -j"$(nproc)" --target llama-server llama-quantize >> $R/build.log 2>&1 || { say "ABORT: llama.cpp build failed"; tail -5 $R/build.log; exit 1; }
fi
say "llama.cpp ready"

say "converting GGUF (model + mmproj)"
python llama.cpp/convert_hf_to_gguf.py "$MERGED" --outfile $R/model-f16.gguf --outtype f16 > $R/convert.log 2>&1 || { say "ABORT: convert failed"; tail -5 $R/convert.log; exit 1; }
python llama.cpp/convert_hf_to_gguf.py "$MERGED" --mmproj --outfile $R/mmproj-f16.gguf --outtype f16 >> $R/convert.log 2>&1 || { say "ABORT: mmproj convert failed"; tail -5 $R/convert.log; exit 1; }
llama.cpp/build/bin/llama-quantize $R/model-f16.gguf $R/model-Q4_K_M.gguf Q4_K_M >> $R/convert.log 2>&1 || say "WARN: quantize failed (f16 still usable)"
say "GGUF done: $(ls -lh $R/*.gguf | awk '{print $9, $5}' | tr '\n' ' ')"

say "starting llama-server"
pkill -f "llama-server.*model-f16" 2>/dev/null
nohup llama.cpp/build/bin/llama-server -m $R/model-f16.gguf --mmproj $R/mmproj-f16.gguf \
  -c 4096 -t 16 -np 1 --port 8081 > $R/server.log 2>&1 &
for i in $(seq 1 60); do sleep 5; curl -sf http://127.0.0.1:8081/health >/dev/null && { say "server up"; break; }; done
curl -sf http://127.0.0.1:8081/health >/dev/null || { say "ABORT: server did not start"; tail -8 $R/server.log; exit 1; }

say "evals"
python scripts/eval_recall.py --set val     --base-url http://127.0.0.1:8081 --out data/reports/recall-val.json     > $R/eval-recall-val.log 2>&1
say "recall val: $(grep -E 'key recall|species, all' $R/eval-recall-val.log | tr '\n' ' ')"
python scripts/eval_recall.py --set holdout --base-url http://127.0.0.1:8081 --out data/reports/recall-holdout.json > $R/eval-recall-holdout.log 2>&1
say "recall holdout: $(grep -E 'key recall|species, all' $R/eval-recall-holdout.log | tr '\n' ' ')"
python scripts/eval_conversation.py --base-url http://127.0.0.1:8081 --max-tokens 220 \
  --only refusals --out data/reports/tuned-refusals.json > $R/eval-conv.log 2>&1
say "conv refusals: $(grep -E 'G3 refusals' $R/eval-conv.log | tr '\n' ' ')"
python scripts/eval_conversation.py --base-url http://127.0.0.1:8081 --max-tokens 220 \
  --only grounded --out data/reports/tuned-grounded.json >> $R/eval-conv.log 2>&1
say "conv grounded: $(grep -E 'G1 grounded|G1b' $R/eval-conv.log | tail -2 | tr '\n' ' ')"
say "DONE — results in /workspace/augury/data/reports/"
