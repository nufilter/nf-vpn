"""Keeps a Cloudflare DNS name (e.g. ipfast.example.com) pointing at clean Fastly IPs. Two modes (set in the bot):

  mci (default): the name always points at the newest Hamrah-e Aval (MCI) IPs in 90.98.x.x — the first 2 IPs of
       each of the last 5 MCI scans = 10 records (sync_mci). Other operators' scans don't change the name.
  asn: one record per operator, pointing at that operator's newest best IP (update).

One A record per operator (DNS only, not proxied). Every record this module creates carries the comment
"nfvpn:AS<asn>", so on a new scan result for an operator its old record is found and removed, and records you
made yourself (no such comment) are never touched.

The API token comes from CF_API_TOKEN in .env, or is set from the bot (stored in the database). It needs
"Zone → DNS → Edit" permission for the domain's zone.
"""
import json
import logging
import os
import time

import db
import httpc

log = logging.getLogger("cfdns")
API = "https://api.cloudflare.com/client/v4"
TAG = "nfvpn:AS"
_last = {}  # asn -> time of the last change (at most one change per operator per minute)
_zone_cache = {}


def token():
    return (db.get_setting("cf_token", "") or os.environ.get("CF_API_TOKEN", "")).strip()


def name():
    return (db.get_setting("cf_dns_name", "") or "ipfast.example.com").strip().lower().rstrip(".")


def enabled():
    return db.get_setting("cf_dns_on", "1") != "0" and bool(token())


def mode():
    return "asn" if db.get_setting("cf_dns_mode", "mci") == "asn" else "mci"


MCI_N, MCI_PER_SCAN = 10, 2


def _h():
    return {"Authorization": "Bearer " + token()}


async def _api(method, path, payload=None):
    code, js = await httpc.json_request(method, API + path, payload, headers=_h(), timeout=30)
    if not isinstance(js, dict) or not js.get("success"):
        errs = (js or {}).get("errors") if isinstance(js, dict) else None
        raise RuntimeError("cloudflare %s %s -> %s %s" % (method, path.split("?")[0], code, json.dumps(errs or js, ensure_ascii=False)[:300]))
    return js


async def zone_id():
    """The zone that holds the record name: tries example.com for ipfast.example.com, then shorter suffixes."""
    n = name()
    if n in _zone_cache:
        return _zone_cache[n]
    parts = n.split(".")
    for i in range(len(parts) - 1):
        cand = ".".join(parts[i:])
        js = await _api("GET", "/zones?name=" + cand)
        if js.get("result"):
            _zone_cache[n] = js["result"][0]["id"]
            return _zone_cache[n]
    raise RuntimeError("no Cloudflare zone for " + n + " (the token can't see it)")


async def records():
    z = await zone_id()
    js = await _api("GET", "/zones/%s/dns_records?type=A&per_page=100&name=%s" % (z, name()))
    return z, js.get("result") or []


async def update(asn, isp, ip):
    """Points the operator's record at ip (old one removed). Returns (status, old_ips):
    status is 'added' / 'same' / 'skipped' / 'throttled'."""
    if not enabled() or not asn or mode() != "asn":
        return "skipped", []
    import scanner
    if not scanner.valid_ip("fastly", ip):  # only Fastly addresses ever go behind the name (never Cloudflare)
        log.warning("dns: %s is not a Fastly address, ignored", ip)
        return "skipped", []
    now = time.time()
    if now - _last.get(asn, 0) < 60:
        return "throttled", []
    z, recs = await records()
    tag = TAG + str(asn)
    mine = [r for r in recs if (r.get("comment") or "").startswith(tag + " ") or (r.get("comment") or "") == tag]
    if any(r.get("content") == ip for r in mine):
        return "same", []
    _last[asn] = now
    # add the new one first, then remove the old ones, so the name never resolves to nothing
    await _api("POST", "/zones/%s/dns_records" % z, {"type": "A", "name": name(), "content": ip, "ttl": 60, "proxied": False,
                                                    "comment": (tag + " " + (isp or ""))[:100]})
    for r in mine:
        try:
            await _api("DELETE", "/zones/%s/dns_records/%s" % (z, r["id"]))
        except Exception as e:
            log.warning("could not remove old record %s: %s", r.get("content"), e)
    log.info("dns %s: AS%s %s -> %s", name(), asn, ",".join(r.get("content", "") for r in mine) or "-", ip)
    return "added", [r.get("content", "") for r in mine]


async def sync_mci(force=False):
    """Makes the name point at exactly the MCI IPs (records the bot made that aren't in the list are removed;
    records you made yourself are never touched). Returns (status, added, removed); status: skipped | throttled |
    noip | same | synced."""
    import mcihosts
    if not force and (not enabled() or mode() != "mci"):
        return "skipped", [], []
    if not token():
        raise RuntimeError("توکن کلودفلر تنظیم نشده")
    now = time.time()
    if not force and now - _last.get("mci", 0) < 60:
        return "throttled", [], []
    _last["mci"] = now
    want = mcihosts.pick(MCI_N, MCI_PER_SCAN)
    if not want:
        return "noip", [], []
    z, recs = await records()
    mine = [r for r in recs if (r.get("comment") or "").startswith(TAG)]
    have = {r.get("content") for r in recs}
    add = [ip for ip in want if ip not in have]
    seen, drop = set(), []
    for r in mine:  # not wanted any more, or a second record with the same IP
        if r.get("content") not in want or r.get("content") in seen:
            drop.append(r)
        seen.add(r.get("content"))
    # add the new ones first, then remove the old ones, so the name never resolves to nothing
    added = []
    for ip in add:
        try:
            await _api("POST", "/zones/%s/dns_records" % z, {"type": "A", "name": name(), "content": ip, "ttl": 60, "proxied": False,
                                                            "comment": "%s%d همراه اول" % (TAG, mcihosts.MCI_ASN)})
            added.append(ip)
        except Exception as e:
            log.warning("could not add %s: %s", ip, e)
    removed = []
    for r in drop:
        try:
            await _api("DELETE", "/zones/%s/dns_records/%s" % (z, r["id"]))
            removed.append(r.get("content", ""))
        except Exception as e:
            log.warning("could not remove old record %s: %s", r.get("content"), e)
    if not added and not removed:
        return "same", [], []
    log.info("dns %s (mci): +%s -%s", name(), ",".join(added) or "-", ",".join(removed) or "-")
    return "synced", added, removed


async def check():
    """For the admin: (ok, text) — can we reach the zone, and what does the name point at now."""
    if not token():
        return False, "توکن تنظیم نشده"
    try:
        _zone_cache.pop(name(), None)
        z, recs = await records()
    except Exception as e:
        return False, str(e)
    return True, recs
