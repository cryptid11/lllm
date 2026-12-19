#!/usr/bin/env bash
# Start both lllm-web instances if they are not running (safe to run repeatedly, e.g. @reboot):
#   personal  127.0.0.1:18772 + Tailscale  (lllm.varie.lol, ~/.config/lllm/web_tokens)
#   guest     127.0.0.1:18773              (lllm.lol, ~/.config/lllm/web_guest_tokens)
# `./services.sh status` shows what runs. The public tunnels belong to the manager project.
set -uo pipefail
cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")"
LOG=~/.local/share/lllm/web.log
mkdir -p ~/.local/share/lllm
TS=$(tailscale ip -4 2>/dev/null | head -1)

start() {  # tmux session, port, extra serve arguments...
  local session=$1 port=$2; shift 2
  if tmux has-session -t "=$session" 2>/dev/null; then echo "$session: already running"; return; fi
  tmux new-session -d -s "$session" -c "$PWD" "python3 lllm_web.py $* --port $port 2>&1 | tee -a $LOG"
  echo "$session: started on port $port"
}

if [ "${1:-}" = status ]; then
  for pair in lllm-web:18772 lllm-web-guest:18773; do
    s=${pair%%:*} p=${pair##*:}
    printf '%-15s tmux=%s  local=%s\n' "$s" "$(tmux has-session -t "=$s" 2>/dev/null && echo up || echo down)" \
      "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$p/" || echo down)"
  done
  exit 0
fi

start lllm-web 18772 serve --bind 127.0.0.1 ${TS:+--bind $TS}
start lllm-web-guest 18773 --guest serve
