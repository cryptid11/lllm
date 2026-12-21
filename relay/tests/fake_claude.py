#!/usr/bin/env python3
"""Stands in for Claude Code's terminal: takes a bracketed paste plus Enter, writes a transcript.

    fake_claude.py TRANSCRIPT WORKDIR
A message with "clip" saves out/clip.mp4; with "wait" it works until Escape.
"""
import json, os, sys, termios, time, tty, uuid
from datetime import datetime, timezone

LOG, DIR = sys.argv[1], sys.argv[2]
RULE = "─" * 40


def log(**entry):
    with open(LOG, "a") as f:
        f.write(json.dumps({"timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                            "uuid": uuid.uuid4().hex, **entry}) + "\n")


def say(*blocks, mid=None):
    for block in blocks:  # like Claude Code: one line per block, same message id
        log(type="assistant", message={"id": mid or "m1", "role": "assistant", "content": [block]})


def draw(busy):
    os.write(1, ("\x1b[2J\x1b[H" + RULE + "\r\n❯\u00a0\r\n" + RULE + "\r\n  ⏵⏵ auto mode on"
                 + (" · esc to interrupt" if busy else "")).encode())


tty.setraw(0, termios.TCSANOW)
os.write(1, b"\x1b[?2004h")
draw(False)
typed, n = b"", 0
while True:
    typed += os.read(0, 65536)
    if not typed.endswith(b"\r"):
        continue
    text = typed[:-1].replace(b"\x1b[200~", b"").replace(b"\x1b[201~", b"").decode().replace("\r", "\n")
    typed, n = b"", n + 1
    draw(True)
    log(type="user", origin={"kind": "human"}, message={"role": "user", "content": text})
    tool = f"t{n}"
    say({"type": "text", "text": "On it."}, {"type": "tool_use", "id": tool, "name": "Bash",
                                            "input": {"command": "python3 vm.py gen", "timeout": 5}}, mid=f"a{n}")
    if "wait" in text:
        while b"\x1b" not in os.read(0, 100):
            pass
        log(type="user", message={"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user]"}]})
        draw(False)
        continue
    if "clip" in text:
        os.makedirs(DIR + "/out", exist_ok=True)
        with open(DIR + "/out/clip.mp4", "wb") as f:
            f.write(b"clip-bytes")
        time.sleep(1.1)
    log(type="user", message={"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tool, "content": "used r8_abcdefghijklmnopqrstuvwxyz"}]})
    log(type="user", isMeta=True, message={"role": "user", "content": "hidden note"})
    log(type="user", origin={"kind": "peer", "name": "helper", "body": "frame saved"},
        message={"role": "user", "content": "<cross-session-message>frame saved</cross-session-message>"})
    say({"type": "text", "text": f"Done, see {DIR}/work/frame.png and .env"}, mid=f"b{n}")
    draw(False)
