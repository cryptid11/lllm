#!/bin/sh
# A throwaway lllm-web for testing Learn clients (Fastlearn): own data folder, own tokens,
# 127.0.0.1 only, no agents or media. Prints a learn-only link and a full link for a browser.
#   web/learn_sandbox.sh [PORT] [DATA_DIR]      (Ctrl-C stops it; DATA_DIR is kept)
set -eu
PORT=${1:-18779}
DATA=${2:-$(mktemp -d "${TMPDIR:-/tmp}/lllm-learn-sandbox.XXXXXX")}
HERE=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$DATA/tokens" "$DATA/learn-tokens"
[ -f "$DATA/tokens/browser" ] || python3 -c 'import secrets; print(secrets.token_hex(32))' > "$DATA/tokens/browser"
[ -f "$DATA/learn-tokens/app" ] || python3 -c 'import secrets; print(secrets.token_hex(32))' > "$DATA/learn-tokens/app"
chmod 600 "$DATA"/tokens/* "$DATA"/learn-tokens/*
cat > "$DATA/config.json" <<J
{"engine": "builtin", "providers": {"local": {"type": "ollama", "base_url": "http://127.0.0.1:9"}},
 "default_provider": "local", "sessions_dir": "$DATA/sessions", "learn": {"enabled": true, "dir": "$DATA/learn"}}
J
echo "data:        $DATA"
echo "learn link:  http://127.0.0.1:$PORT/#t=$(cat "$DATA/learn-tokens/app")&learn=1"
echo "browser:     http://127.0.0.1:$PORT/#t=$(cat "$DATA/tokens/browser")"
export LLLM_CONFIG="$DATA/config.json" LLLM_WEB_TOKENS="$DATA/tokens" LLLM_WEB_LEARN_TOKENS="$DATA/learn-tokens"
unset LLLM_LEARN_DIR
exec python3 "$HERE/lllm_web.py" serve --port "$PORT"
