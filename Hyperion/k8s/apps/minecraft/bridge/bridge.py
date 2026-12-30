#!/usr/bin/env python3
"""Minecraft <-> Discord bridge for the Horizon server.

No server changes: it reads the server's chat through Horizon's own control
API (loopback, token in /data/.horizon/api.json) and writes replies back with
tellraw through the same API.

  in-game chat  -> Discord #minecraft, posted through a channel webhook whose
                   username is the player (an "@guppy" becomes a real mention
                   of the Hermes bot).
  Discord (and the threads Hermes opens) -> in-game chat via tellraw.

Runs as a sidecar in the minecraft pod so it shares the loopback the API
listens on.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
CHANNEL_ID = os.environ.get("DISCORD_CHANNEL_ID", "1197701830738714634")
GUILD_ID = os.environ.get("DISCORD_GUILD_ID", "1149216582564839426")
BOT_USER_ID = os.environ.get("DISCORD_BOT_USER_ID", "1511250235739869356")
API_JSON = os.environ.get("HORIZON_API_JSON", "/data/.horizon/api.json")
HOST_HEADER = os.environ.get("HORIZON_HOST_HEADER", "")   # tests only (port-forward)
DRY = os.environ.get("BRIDGE_DRY", "") == "1"
DISCORD = "https://discord.com/api/v10"
UA = "DiscordBot (https://github.com/stevengann/homelab, 1.0)"
EVENT_TYPES = "chat,join,leave,death,kick"
MENTION_RE = re.compile(r"@\s?(?:guppy|guppi)\b", re.IGNORECASE)


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def http_json(url, method="GET", body=None, headers=None, timeout=20):
    data = None
    h = {"User-Agent": UA}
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


def dapi(method, path, body=None):
    return http_json(DISCORD + path, method, body, {"Authorization": "Bot " + BOT_TOKEN})


_api = None


def horizon(method, path, body=None):
    """Call Horizon's control API (supervisor). Reloads api.json after a failure."""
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


def translate(text):
    """Turn an in-game @guppy into a real Discord mention of the bot."""
    return MENTION_RE.sub("<@%s>" % BOT_USER_ID, text)


_webhook = None


def webhook():
    global _webhook
    if _webhook:
        return _webhook
    hooks = dapi("GET", "/channels/%s/webhooks" % CHANNEL_ID) or []
    for h in hooks:
        if h.get("name") == "Minecraft" and h.get("token"):
            _webhook = (h["id"], h["token"])
            return _webhook
    h = dapi("POST", "/channels/%s/webhooks" % CHANNEL_ID, {"name": "Minecraft"})
    if h and h.get("token"):
        _webhook = (h["id"], h["token"])
        log("created channel webhook", h["id"])
    return _webhook


def webhook_post(content, username="Minecraft", mentions=True):
    w = webhook()
    if not w:
        return
    body = {"content": content[:1900], "username": username[:80]}
    body["allowed_mentions"] = {"parse": ["users"]} if mentions else {"parse": []}
    if DRY:
        log("DRY discord <-", username, repr(content[:120]))
        return
    http_json("%s/webhooks/%s/%s" % (DISCORD, w[0], w[1]), "POST", body)


def tellraw(segments):
    """segments: [(text, colour or None), ...]"""
    comp = []
    for text, colour in segments:
        d = {"text": text}
        if colour:
            d["color"] = colour
        comp.append(d)
    line = "tellraw @a " + json.dumps(comp, ensure_ascii=False)
    if DRY:
        log("DRY minecraft <-", line[:160])
        return
    r = horizon("POST", "/command", {"line": line})
    if r is None:
        log("tellraw failed")


def handle_event(ev):
    kind = ev.get("type")
    name = ev.get("name") or ev.get("display_name") or "?"
    if kind == "chat":
        msg = ev.get("message", "")
        webhook_post(translate(msg), username=name, mentions=True)
    elif kind == "death":
        webhook_post("%s died" % name, mentions=False)
    elif kind == "join":
        webhook_post("%s joined the game" % name, mentions=False)
    elif kind == "leave":
        webhook_post("%s left the game" % name, mentions=False)
    elif kind == "kick":
        webhook_post("%s was kicked" % name, mentions=False)


def mc_to_discord_forever():
    r = horizon("GET", "/events?since=0&types=%s" % EVENT_TYPES)
    cursor = (r or {}).get("next", 0)
    log("events cursor at", cursor)
    while True:
        r = horizon("GET", "/events?since=%s&types=%s" % (cursor, EVENT_TYPES))
        if r is not None:
            for ev in r.get("events", []):
                try:
                    handle_event(ev)
                except Exception as e:  # noqa: BLE001
                    log("event error", e)
            cursor = r.get("next", cursor)
        time.sleep(1)


def relay_msg(name, content, where=""):
    if not content:
        return
    tag = "[Discord%s]" % ("/" + where if where else "")
    tellraw([(tag + " ", "dark_aqua"), (name + ": ", "aqua"), (content, None)])


def discord_to_mc_forever():
    r = dapi("GET", "/channels/%s/messages?limit=1" % CHANNEL_ID)
    cursor = int(r[0]["id"]) if r else 0
    threads = {}  # thread id -> last relayed message id
    log("discord channel cursor at", cursor)
    while True:
        msgs = dapi("GET", "/channels/%s/messages?after=%s&limit=100" % (CHANNEL_ID, cursor))
        if msgs:
            for m in sorted(msgs, key=lambda x: int(x["id"])):
                cursor = max(cursor, int(m["id"]))
                if m.get("webhook_id"):
                    continue  # our own posts (in-game chat mirrored out)
                a = m.get("author") or {}
                name = a.get("global_name") or a.get("username") or "?"
                relay_msg(name, (m.get("content") or "").strip())
        active = dapi("GET", "/guilds/%s/threads/active" % GUILD_ID) or {}
        for t in active.get("threads", []):
            if t.get("parent_id") != CHANNEL_ID:
                continue
            tid = t["id"]
            if tid not in threads:
                threads[tid] = int(tid)  # thread id is the message it started from
            tm = dapi("GET", "/channels/%s/messages?after=%s&limit=100" % (tid, threads[tid]))
            if tm:
                for m in sorted(tm, key=lambda x: int(x["id"])):
                    threads[tid] = max(threads[tid], int(m["id"]))
                    if m.get("webhook_id"):
                        continue
                    a = m.get("author") or {}
                    name = a.get("global_name") or a.get("username") or "?"
                    relay_msg(name, (m.get("content") or "").strip(), where=t.get("name", ""))
        time.sleep(2)


def main():
    if not BOT_TOKEN:
        log("DISCORD_BOT_TOKEN is empty; refusing to start")
        sys.exit(1)
    log("bridge starting: channel", CHANNEL_ID, "bot", BOT_USER_ID, "dry" if DRY else "")
    import threading
    t = threading.Thread(target=mc_to_discord_forever, daemon=True)
    t.start()
    discord_to_mc_forever()


if __name__ == "__main__":
    main()
