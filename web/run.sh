#!/usr/bin/env bash
# (Re)start lllm-web in its tmux session; it listens on 127.0.0.1:${LLLM_WEB_PORT:-18772},
# plus LLLM_WEB_BIND if set (e.g. the Tailscale address: reachable from your own devices only).
set -euo pipefail
cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")"
SESSION=lllm-web
tmux kill-session -t "=$SESSION" 2>/dev/null || true
mkdir -p ~/.local/share/lllm
tmux new-session -d -s "$SESSION" -c "$PWD" \
  "python3 lllm_web.py serve --port ${LLLM_WEB_PORT:-18772} --bind 127.0.0.1 ${LLLM_WEB_BIND:+--bind $LLLM_WEB_BIND} 2>&1 | tee -a ~/.local/share/lllm/web.log"
echo "lllm-web running in tmux session $SESSION"
