"""Backups of the panels' Xray core config + hosts, restoring them, and the "fixes" applied on top:

  * Google (Gemini, AI Studio, search captcha) goes out through Cloudflare WARP, so every location gets an IP
    Google accepts.
  * Instagram goes out through WARP too (the clips-without-sound problem comes from Meta limiting some
    datacenter IPs).
  * Known ad / tracking servers (Google ads, AdsWizz audio ads used by Spotify and SoundCloud, …) are blocked.
  * Sniffing (http, tls, quic) is turned on for the user inbounds, so the rules above see the domain names.

Everything the bot adds carries "nf-" (rule tags, outbound tags), so applying again replaces it instead of adding
it twice. Before every apply a backup is taken; the first backup of each panel is the "base" one (the state
before the bot ever changed anything) and is never deleted. After an apply the core and the nodes are checked;
if the core doesn't start or a node that was connected drops, the backup is put back by itself.
"""
import asyncio
import base64
import copy
import datetime
import json
import os
import re
import secrets
import time

import config as C
import httpc

DIR = os.path.join(C.DATA_DIR, "panel_backups")
os.makedirs(DIR, exist_ok=True)
KEEP = 15  # newest backups kept per panel (besides the base one)

WARP_TAG, BLOCK_TAG = "nf-warp", "nf-block"

GOOGLE = ["domain:google.com", "domain:gemini.google", "domain:googleapis.com", "domain:gstatic.com", "domain:recaptcha.net",
          "domain:googleusercontent.com", "domain:withgoogle.com", "domain:aistudio.google.com", "domain:notebooklm.google",
          "domain:deepmind.google", "domain:labs.google", "domain:bard.google.com"]
# (googleapis/gstatic also carry YouTube's API calls; video itself stays on googlevideo.com, which is not routed)
INSTAGRAM = ["domain:instagram.com", "domain:cdninstagram.com", "domain:fbcdn.net", "domain:facebook.com", "domain:fb.com",
             "domain:fbsbx.com", "domain:facebook.net"]
ADS = ["domain:doubleclick.net", "domain:googlesyndication.com", "domain:googleadservices.com", "domain:googletagservices.com",
       "full:adservice.google.com", "full:imasdk.googleapis.com", "domain:adswizz.com", "full:adeventtracker.spotify.com",
       "full:ads-fa.spotify.com", "domain:moatads.com", "domain:adnxs.com", "domain:scorecardresearch.com", "domain:app-measurement.com"]
SNIFF = ["http", "tls", "quic"]
USER_PROTOCOLS = ("vless", "vmess", "trojan", "shadowsocks")


# ---------- backups ----------
def _slug(url):
    return re.sub(r"[^a-z0-9.-]+", "_", url.split("://")[-1].lower()).strip("_")[:60]


def _write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


async def backup(panel):
    """Saves the panel's core config and hosts. Returns the file path (the base backup too, if it's the first)."""
    core = await panel.api("GET", "/api/core/config")
    hosts = await panel.get_hosts()
    if not isinstance(core, dict) or not core:
        raise RuntimeError("core config is empty")
    data = {"panel": panel.url, "at": int(time.time()), "core": core, "hosts": hosts}
    s = _slug(panel.url)
    base = os.path.join(DIR, s + "_base.json")
    if not os.path.exists(base):
        _write(base, data)
    path = os.path.join(DIR, "%s_%d.json" % (s, data["at"]))
    n = 1
    while os.path.exists(path):  # two backups in the same second must not overwrite each other
        path = os.path.join(DIR, "%s_%d-%d.json" % (s, data["at"], n))
        n += 1
    _write(path, data)
    old = sorted(f for f in os.listdir(DIR) if f.startswith(s + "_") and not f.endswith("_base.json") and f.endswith(".json"))
    for f in old[:-KEEP]:
        os.remove(os.path.join(DIR, f))
    return path


def base_backup(url):
    path = os.path.join(DIR, _slug(url) + "_base.json")
    if not os.path.exists(path):
        return None, None
    with open(path, encoding="utf-8") as f:
        return path, json.load(f)


async def restore(panel, data, hosts_too=True):
    """Puts a backup back exactly as it was."""
    await panel.api("PUT", "/api/core/config", data["core"])
    if hosts_too and isinstance(data.get("hosts"), dict) and data["hosts"]:
        await panel.set_hosts(data["hosts"])


# ---------- health ----------
async def health(panel):
    """(core started, {node name: status})."""
    core = await panel.api("GET", "/api/core")
    started = bool((core or {}).get("started"))
    try:
        nodes = await panel.api("GET", "/api/nodes")
    except Exception:
        nodes = []
    return started, {str(n.get("name") or n.get("id")): n.get("status") for n in (nodes or []) if isinstance(n, dict)}


async def _wait_ok(panel, before_nodes, seconds=45):
    """Waits for the core and every node that was connected before. Returns '' or what's wrong."""
    want = [n for n, st in before_nodes.items() if st == "connected"]
    bad = "core did not start"
    end = time.time() + seconds
    while time.time() < end:
        await asyncio.sleep(5)
        try:
            started, nodes = await health(panel)
        except Exception as e:
            bad = str(e)[:150]
            continue
        down = [n for n in want if nodes.get(n) != "connected"]
        if started and not down:
            return ""
        bad = "core did not start" if not started else "nodes down: " + ", ".join(down)
    return bad


# ---------- Cloudflare WARP account (WireGuard) ----------
_P = 2 ** 255 - 19


def _x25519(k, u):
    """RFC 7748 X25519 (pure Python, only used once to make the WARP key)."""
    k = bytearray(k)
    k[0] &= 248
    k[31] &= 127
    k[31] |= 64
    k = int.from_bytes(k, "little")
    x1 = int.from_bytes(u, "little") & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in reversed(range(255)):
        kt = (k >> t) & 1
        swap ^= kt
        if swap:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = kt
        a, b = (x2 + z2) % _P, (x2 - z2) % _P
        aa, bb = a * a % _P, b * b % _P
        e = (aa - bb) % _P
        c, d = (x3 + z3) % _P, (x3 - z3) % _P
        da, cb = d * a % _P, c * b % _P
        x3, z3 = (da + cb) ** 2 % _P, x1 * (da - cb) ** 2 % _P
        x2, z2 = aa * bb % _P, e * (aa + 121665 * e) % _P
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(32, "little")


async def warp_account():
    """A free WARP account, made once and kept in the database. Returns the dict used by the outbound."""
    import db
    saved = db.get_setting("warp_account", "")
    if saved:
        try:
            return json.loads(saved)
        except ValueError:
            pass
    priv = secrets.token_bytes(32)
    pub = _x25519(priv, (9).to_bytes(32, "little"))
    tos = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")
    code, js = await httpc.json_request(
        "POST", "https://api.cloudflareclient.com/v0a2158/reg",
        {"key": base64.b64encode(pub).decode(), "install_id": "", "fcm_token": "", "tos": tos, "model": "PC",
         "serial_number": "", "locale": "en_US"},
        headers={"CF-Client-Version": "a-6.10-2158", "User-Agent": "okhttp/3.12.1"}, timeout=30)
    try:
        cfg = js["config"]
        peer = cfg["peers"][0]
        cid = base64.b64decode(cfg["client_id"])
        acc = {"secretKey": base64.b64encode(bytearray(priv)).decode(),
               "address": [cfg["interface"]["addresses"]["v4"] + "/32", cfg["interface"]["addresses"]["v6"] + "/128"],
               "publicKey": peer["public_key"], "reserved": list(cid[:3])}
    except (KeyError, IndexError, TypeError, ValueError):
        raise RuntimeError("WARP registration failed (%s): %s" % (code, str(js)[:200]))
    db.set_setting("warp_account", json.dumps(acc))
    return acc


def warp_outbound(acc):
    return {"tag": WARP_TAG, "protocol": "wireguard",
            "settings": {"secretKey": acc["secretKey"], "address": acc["address"], "mtu": 1280, "reserved": acc["reserved"],
                         "peers": [{"publicKey": acc["publicKey"], "allowedIPs": ["0.0.0.0/0", "::/0"],
                                    "endpoint": "engage.cloudflareclient.com:2408"}]}}


# ---------- the fixes ----------
def _is_api_rule(r):
    tags = r.get("inboundTag") or []
    tags = [tags] if isinstance(tags, str) else tags
    return str(r.get("outboundTag", "")).lower() == "api" or any(str(t).lower() == "api" for t in tags)


def apply_fixes(core, acc):
    """Returns a new core config with the fixes (the given one is not changed)."""
    cfg = copy.deepcopy(core)
    outs = [o for o in cfg.get("outbounds") or [] if o.get("tag") not in (WARP_TAG, BLOCK_TAG)]
    if not outs:
        raise RuntimeError("the core config has no outbounds")
    outs.append(warp_outbound(acc))
    outs.append({"tag": BLOCK_TAG, "protocol": "blackhole", "settings": {}})
    cfg["outbounds"] = outs  # the first outbound (the default route) stays first

    routing = cfg.setdefault("routing", {})
    rules = [r for r in routing.get("rules") or [] if not str(r.get("ruleTag", "")).startswith("nf-")]
    mine = [{"type": "field", "ruleTag": "nf-ads", "domain": ADS, "outboundTag": BLOCK_TAG},
            {"type": "field", "ruleTag": "nf-google", "domain": GOOGLE, "outboundTag": WARP_TAG},
            {"type": "field", "ruleTag": "nf-instagram", "domain": INSTAGRAM, "outboundTag": WARP_TAG}]
    at = 0
    while at < len(rules) and _is_api_rule(rules[at]):  # Marzban's API rule stays on top
        at += 1
    routing["rules"] = rules[:at] + mine + rules[at:]

    for ib in cfg.get("inbounds") or []:
        if ib.get("protocol") in USER_PROTOCOLS:
            sn = ib.setdefault("sniffing", {})
            sn["enabled"] = True
            sn["destOverride"] = list(dict.fromkeys(list(sn.get("destOverride") or []) + SNIFF))
    return cfg


async def apply(panel):
    """Backup → apply → check (→ automatic restore). Returns (ok, text)."""
    path = await backup(panel)
    with open(path, encoding="utf-8") as f:
        before = json.load(f)
    acc = await warp_account()
    new = apply_fixes(before["core"], acc)
    try:
        _, nodes = await health(panel)
    except Exception:
        nodes = {}
    await panel.api("PUT", "/api/core/config", new)
    bad = await _wait_ok(panel, nodes)
    if not bad:
        return True, "ok"
    await restore(panel, before, hosts_too=False)  # hosts were not touched by apply
    bad2 = await _wait_ok(panel, nodes)
    return False, "%s — the backup was put back%s" % (bad, "" if not bad2 else " but: " + bad2)
