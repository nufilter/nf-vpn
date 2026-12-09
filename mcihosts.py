"""Puts the newest clean Fastly IPs that Hamrah-e Aval (MCI) users found into the Fastly configs of your panels.

Panel 1 is the free panel from .env; more panels (e.g. your 2nd and 3rd) are added from the bot and kept in the
database. Every panel gets the same 8 IPs, each into its own slots.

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
import json
import logging
import time
from urllib.parse import urlparse

import db
from panel import Panel

log = logging.getLogger("mcihosts")

MCI_ASN = 197207
NET = ipaddress.ip_network("90.98.0.0/16")
SLOTS = 8
PER_SCAN = 2
MIN_GAP = 120  # seconds between two panel updates
MAX_EXTRA = 4  # panels added from the bot (besides the .env one)
_lock = asyncio.Lock()
_last = 0.0
_cache = {}  # (url, user, password) -> Panel (keeps the login token)


def enabled():
    return db.get_setting("mci_hosts_on", "1") != "0"


def in_range(ip):
    try:
        a = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return False
    return a.version == 4 and a in NET


def pick(n=SLOTS, per_scan=PER_SCAN):
    """The newest MCI 90.98 IPs, best/newest first: the first per_scan of each scan (newest scan first) until n."""
    out = []
    for ips in db.clean_recent_reports("fastly", MCI_ASN):
        took = 0
        for ip in ips:
            if took >= per_scan or len(out) >= n:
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


# ---------- the panels ----------
def clean_url(url):
    url = (url or "").strip().split("#")[0].rstrip("/")
    if url.endswith("/dashboard"):
        url = url[:-len("/dashboard")]
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("url")
    return url


def extra_panels():
    """[{"url", "user", "pw"}, …] added from the bot."""
    try:
        lst = json.loads(db.get_setting("mci_panels", "") or "[]")
    except ValueError:
        return []
    return [p for p in lst if isinstance(p, dict) and p.get("url") and p.get("user")]


def _save(lst):
    db.set_setting("mci_panels", json.dumps(lst, ensure_ascii=False))


def add_panel(url, user, pw):
    lst = [p for p in extra_panels() if not (p["url"] == url and p["user"] == user)]
    if len(lst) >= MAX_EXTRA:
        raise ValueError("full")
    lst.append({"url": url, "user": user, "pw": pw})
    _save(lst)


def remove_panel(n):
    """n: 0-based index into extra_panels()."""
    lst = extra_panels()
    if 0 <= n < len(lst):
        lst.pop(n)
        _save(lst)


def panel_obj(url, user, pw):
    k = (url, user, pw)
    if k not in _cache:
        _cache[k] = Panel(url, user, pw)
    return _cache[k]


def panels():
    """[(name, Panel), …]: the .env free panel first, then the ones added from the bot."""
    import freevpn
    out = []
    if freevpn.FREE:
        out.append((urlparse(freevpn.FREE.url).hostname or "panel", freevpn.FREE))
    for p in extra_panels():
        out.append((urlparse(p["url"]).hostname or p["url"], panel_obj(p["url"], p["user"], p.get("pw", ""))))
    return out


async def test_panel(url, user, pw):
    """Logs in and counts the slots. Returns the number of 90.98 hosts; raises on failure."""
    return len(slots(await Panel(url, user, pw).get_hosts()))


# ---------- updating ----------
async def _apply(panel, ips):
    """Puts ips into this panel's slots. Returns (status, [(remark, old, new), …])."""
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
    return "updated", changes


async def update(force=False, plist=None):
    """Updates every panel. Returns (status, [(panel name, status, changes or error text), …]).
    status: off | wait | noip | nopanel | done."""
    global _last
    if not force and not enabled():
        return "off", []
    plist = panels() if plist is None else plist
    if not plist:
        return "nopanel", []
    async with _lock:
        if not force and time.time() - _last < MIN_GAP:
            return "wait", []
        _last = time.time()  # also after a failure, so a down panel isn't retried (and reported) on every scan
        ips = pick()
        if not ips:
            return "noip", []
        out = []
        for name, p in plist:
            try:
                st, ch = await _apply(p, ips)
            except Exception as e:
                st, ch = "error", str(e)[:200]
            if st == "updated":
                log.info("mci hosts %s: %s", name, ", ".join("%s→%s" % (o, n) for _, o, n in ch))
            out.append((name, st, ch))
        db.set_setting("mci_hosts_at", int(time.time()))
        return "done", out


# ---------- the DNS name on the configs ----------
def fastly_hosts(hosts, dom):
    """[(tag, index, host)] whose address is a Fastly IP (any range) or already the DNS name."""
    import scanner
    out = []
    for tag, lst in (hosts or {}).items():
        for i, h in enumerate(lst or []):
            ad = str((h or {}).get("address") or "").strip().lower() if isinstance(h, dict) else ""
            if ad and (ad == dom or scanner.valid_ip("fastly", ad)):
                out.append((tag, i, h))
    return out


async def put_domain(dom, plist=None):
    """Sets the address of every Fastly host on every panel to dom (SNI, host, port… unchanged), then stops the
    per-IP slot swapping (the DNS name does that job now). Returns [(panel name, changed count or error text)]."""
    dom = dom.strip().lower().rstrip(".")
    out = []
    for name, p in (panels() if plist is None else plist):
        try:
            hosts = await p.get_hosts()
            n = 0
            for tag, i, h in fastly_hosts(hosts, dom):
                if h.get("address") != dom:
                    hosts[tag][i]["address"] = dom
                    n += 1
            if n:
                await p.set_hosts(hosts)
            out.append((name, n))
        except Exception as e:
            out.append((name, str(e)[:200]))
    if any(isinstance(x, int) for _, x in out):
        db.set_setting("mci_hosts_on", "0")
    return out


async def put_ips(dom, plist=None):
    """Undoes put_domain: every host whose address is dom gets one of the 8 picked 90.98 IPs back (in turn), and the
    per-IP slot swapping is turned on again. Returns (ips, [(panel name, changed count or error text)])."""
    dom = dom.strip().lower().rstrip(".")
    ips = pick()
    if not ips:
        return [], []
    out = []
    for name, p in (panels() if plist is None else plist):
        try:
            hosts = await p.get_hosts()
            n = 0
            for tag, lst in hosts.items():
                for i, h in enumerate(lst or []):
                    if isinstance(h, dict) and str(h.get("address") or "").strip().lower().rstrip(".") == dom:
                        hosts[tag][i]["address"] = ips[n % len(ips)]
                        n += 1
            if n:
                await p.set_hosts(hosts)
            out.append((name, n))
        except Exception as e:
            out.append((name, str(e)[:200]))
    db.set_setting("mci_hosts_on", "1")
    return ips, out


async def status():
    """([(panel name, [(remark, address)] or error text)], picked IPs) for the admin menu."""
    import cfdns
    dom = cfdns.name()
    out = []
    for name, p in panels():
        try:
            hs = await p.get_hosts()
            sl = slots(hs) or [x for x in fastly_hosts(hs, dom) if x[2].get("address") == dom][:20]
            out.append((name, [(h.get("remark") or tag, h["address"]) for tag, _, h in sl]))
        except Exception as e:
            out.append((name, str(e)[:200]))
    return out, pick()
