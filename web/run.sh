#!/usr/bin/env bash
# (Re)start lllm-web in its tmux session; it listens on 127.0.0.1:${LLLM_WEB_PORT:-18772}.
set -euo pipefail
cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")"
SESSION=lllm-web
tmux kill-session -t "=$SESSION" 2>/dev/null || true
mkdir -p ~/.local/share/lllm
tmux new-session -d -s "$SESSION" -c "$PWD" \
  "python3 lllm_web.py serve --port ${LLLM_WEB_PORT:-18772} 2>&1 | tee -a ~/.local/share/lllm/web.log"
echo "lllm-web running in tmux session $SESSION"
