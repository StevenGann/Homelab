#!/usr/bin/env python3
"""Minecraft chat -> Guppy (Hermes) -> Minecraft chat.

No server changes: chat is read from Horizon's control API on loopback
(token in /data/.horizon/api.json) and the answer goes back in as tellraw
through the same API.

An in-game message that mentions @guppy is sent to the Hermes API server as a
turn on a dedicated session (X-Hermes-Session-Id), and Guppy's answer is spoken
back into game chat as <GUPPI> ... — plain text, split into chat-sized lines.

Runs as a sidecar in the minecraft pod so it shares the loopback the Horizon
API listens on.
"""
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.request

HERMES_URL = os.environ.get("HERMES_API_URL", "http://hermes-api.hermes.svc.cluster.local:8646").rstrip("/")
HERMES_KEY = os.environ.get("HERMES_API_KEY", "").strip()
SESSION_ID = os.environ.get("HERMES_SESSION_ID", "minecraft-chat")
SPEAKER = os.environ.get("HERMES_SPEAKER_NAME", "GUPPI")
API_JSON = os.environ.get("HORIZON_API_JSON", "/data/.horizon/api.json")
HOST_HEADER = os.environ.get("HORIZON_HOST_HEADER", "")   # tests only (port-forward)
DRY = os.environ.get("BRIDGE_DRY", "") == "1"
EVENT_TYPES = "chat"
MENTION_RE = re.compile(r"gup", re.IGNORECASE)


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def http_json(url, method="GET", body=None, headers=None, timeout=20):
    data = None
    h = {"User-Agent": "hermes-minecraft-bridge/1.0"}
    if headers:
        h.update(headers)
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        try:
            detail = e.read()[:300].decode("utf-8", "replace")
        except Exception:
            detail = ""
        log("HTTP", e.code, method, url.split("?")[0], detail)
        return None
    except Exception as e:  # noqa: BLE001
        log("ERR", type(e).__name__, e, url.split("?")[0])
        return None


_api = None


def horizon(method, path, body=None):
    """Horizon's control API (the supervisor on 127.0.0.1). Reload api.json on failure."""
    global _api
    for attempt in (0, 1):
        if _api is None:
            try:
                with open(API_JSON) as f:
                    a = json.load(f)
                _api = {"address": a["address"], "token": a["token"]}
            except Exception as e:  # noqa: BLE001
                log("api.json unreadable:", e)
                return None
        headers = {"Authorization": "Bearer " + _api["token"]}
        if HOST_HEADER:
            headers["Host"] = HOST_HEADER
        r = http_json("http://%s/api/v1%s" % (_api["address"], path), method, body, headers)
        if r is not None or attempt:
            return r
        _api = None  # address may have moved (supervisor restart); reload and retry once
    return None


def clean(text):
    """Plain text for Minecraft chat: no markdown fences, emphasis or headings."""
    text = re.sub(r"```[a-zA-Z0-9_-]*\n?(.*?)```", r"\1", text, flags=re.S)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = re.sub(r"^\s*#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"^\s*[*-]\s+", "", text, flags=re.M)
    # the model sometimes prefixes its own name — the bridge adds it
    text = re.sub(r"^\s*<?\s*%s\s*>?\s*:?\s*" % re.escape(SPEAKER), "", text, flags=re.I)
    return text.strip()


def chunks(text, limit=240, most=8):
    out = []
    for line in clean(text).splitlines():
        line = line.strip()
        if not line:
            continue
        while len(line) > limit:
            cut = line.rfind(" ", 0, limit)
            if cut < limit // 2:
                cut = limit
            out.append(line[:cut].rstrip())
            line = line[cut:].strip()
        out.append(line)
    if len(out) > most:
        out = out[:most]
        out[-1] = out[-1][: limit - 1].rstrip() + "…"
    return out


def tellraw(speaker, text):
    comp = [
        {"text": "<", "color": "gray"},
        {"text": speaker, "color": "aqua"},
        {"text": "> ", "color": "gray"},
        {"text": text},
    ]
    line = "tellraw @a " + json.dumps(comp, ensure_ascii=False)
    if DRY:
        log("DRY tellraw", line[:160])
        return
    if horizon("POST", "/command", {"line": line}) is None:
        log("tellraw failed")


def ask_hermes(player, message):
    prompt = (
        "[Minecraft chat] %s says: %s\n\n"
        "(You are Guppy, replying in the Minecraft server's chat as <%s>. "
        "Answer in one or two short plain-text lines; no markdown, no code blocks.)"
        % (player, message, SPEAKER)
    )
    if DRY:
        log("DRY hermes <-", repr(prompt[:120]))
        return "pong (dry)"
    r = None
    for attempt in range(5):
        r = http_json(
            HERMES_URL + "/v1/chat/completions",
            "POST",
            {"model": "hermes-agent", "messages": [{"role": "user", "content": prompt}], "stream": False},
            {"Authorization": "Bearer " + HERMES_KEY, "X-Hermes-Session-Id": SESSION_ID, "Accept": "application/json"},
            timeout=600,
        )
        if r:
            break
        if attempt < 4:   # a Hermes restart or node hiccup should not drop a question
            log("hermes unreachable, retrying in 10s")
            time.sleep(10)
    if not r:
        return None
    try:
        return (r["choices"][0]["message"]["content"] or "").strip()
    except Exception as e:  # noqa: BLE001
        log("bad hermes response:", e, str(r)[:200])
        return None


def worker(q):
    while True:
        player, message = q.get()
        t0 = time.time()
        log("ask <-", player, repr(message[:120]))
        answer = ask_hermes(player, message)
        if not answer:
            tellraw(SPEAKER, "(no answer — Hermes did not reply)")
            log("no answer in", round(time.time() - t0, 1), "s")
            continue
        lines = chunks(answer)
        log("answer ->", round(time.time() - t0, 1), "s,", len(lines), "line(s)")
        for line in lines:
            tellraw(SPEAKER, line)
            time.sleep(0.3)


def main():
    if not HERMES_KEY:
        log("HERMES_API_KEY is empty; refusing to start")
        sys.exit(1)
    log("bridge starting:", HERMES_URL, "session", SESSION_ID, "dry" if DRY else "")
    q = queue.Queue()
    threading.Thread(target=worker, args=(q,), daemon=True).start()

    r = horizon("GET", "/events?since=0&types=%s" % EVENT_TYPES)
    cursor = (r or {}).get("next", 0)
    log("events cursor at", cursor)
    while True:
        r = horizon("GET", "/events?since=%s&types=%s" % (cursor, EVENT_TYPES))
        if r is not None:
            for ev in r.get("events", []):
                if ev.get("type") != "chat":
                    continue
                msg = ev.get("message", "")
                if not MENTION_RE.search(msg):
                    continue
                name = ev.get("name") or "?"
                q.put((name, msg))
                log("mention", name, repr(msg[:120]))
            cursor = r.get("next", cursor)
        time.sleep(1)


if __name__ == "__main__":
    main()
