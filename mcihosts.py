"""Puts the newest clean Fastly IPs that Hamrah-e Aval (MCI) users found into the free panel's Fastly configs.

How the configs are found: in Marzban's Host Settings, every host whose address is a 90.98.x.x IP is a slot
(numbered in the order the panel lists them, at most 8). Nothing else is touched — other hosts, ports, SNI,
remarks all stay as they are; only the address of those slots changes.

Which IPs: the newest MCI Fastly scan reports, newest first; from each report the first 2 IPs of its list that are
in 90.98.0.0/16 (the app sends its list best-first). 4 scans × 2 = 8 IPs. A scan with fewer 90.98 IPs is topped
up from the next older scan, and an IP already picked is not repeated. If fewer than 8 are found, the rest of the
slots keep the IPs they already have.
"""
import asyncio
import ipaddress
import logging
import time

import db

log = logging.getLogger("mcihosts")

MCI_ASN = 197207
NET = ipaddress.ip_network("90.98.0.0/16")
SLOTS = 8
PER_SCAN = 2
MIN_GAP = 120  # seconds between two panel updates
_lock = asyncio.Lock()
_last = 0.0


def enabled():
    return db.get_setting("mci_hosts_on", "1") != "0"


def in_range(ip):
    try:
        a = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return False
    return a.version == 4 and a in NET


def pick(n=SLOTS):
    """The IPs to put into the slots, best/newest first."""
    out = []
    for ips in db.clean_recent_reports("fastly", MCI_ASN):
        took = 0
        for ip in ips:
            if took >= PER_SCAN or len(out) >= n:
                break
            if in_range(ip) and ip not in out:
                out.append(ip)
                took += 1
        if len(out) >= n:
            break
    return out


def slots(hosts):
    """[(tag, index, host), …] — the hosts whose address is a 90.98 IP, in panel order, at most SLOTS."""
    out = []
    for tag, lst in (hosts or {}).items():
        for i, h in enumerate(lst or []):
            if isinstance(h, dict) and in_range(h.get("address") or ""):
                out.append((tag, i, h))
                if len(out) >= SLOTS:
                    return out
    return out


async def update(panel, force=False):
    """Returns (status, [(remark, old, new), …]). status: off | wait | noslot | noip | same | updated."""
    global _last
    if not force and not enabled():
        return "off", []
    if panel is None:
        raise RuntimeError("free panel is not set in .env")
    async with _lock:
        if not force and time.time() - _last < MIN_GAP:
            return "wait", []
        _last = time.time()  # also after a failure, so a down panel isn't retried (and reported) on every scan
        ips = pick()
        if not ips:
            return "noip", []
        hosts = await panel.get_hosts()
        sl = slots(hosts)
        if not sl:
            return "noslot", []
        current = [h["address"] for _, _, h in sl]
        # IPs already sitting in a slot stay where they are; new ones go into the slots of IPs that dropped out
        keep = set(ips)
        new = [ip for ip in ips if ip not in current]
        changes = []
        for tag, i, h in sl:
            if h["address"] in keep or not new:
                continue
            ip = new.pop(0)
            changes.append((h.get("remark") or tag, h["address"], ip))
            hosts[tag][i]["address"] = ip
        if not changes:
            return "same", []
        await panel.set_hosts(hosts)
        db.set_setting("mci_hosts_at", int(time.time()))
        log.info("mci hosts: %s", ", ".join("%s→%s" % (o, n) for _, o, n in changes))
        return "updated", changes


async def status(panel):
    """(slots [(remark, address)], picked IPs) for the admin menu."""
    hosts = await panel.get_hosts() if panel else {}
    return [(h.get("remark") or tag, h["address"]) for tag, _, h in slots(hosts)], pick()
