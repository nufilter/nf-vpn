#!/bin/bash
# Change the Marzban panel the bot uses (address, username, password).  Usage (as root):  bash setpanel.sh
# Asks for the new values, tests the login, and only then saves them to .env and restarts the bot.
set -e
DEST=/opt/freevpn_bot
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
[ -f "$DEST/.env" ] || { echo "$DEST/.env not found — run install.sh first"; exit 1; }
cd "$DEST"

cur() { grep -E "^$1=" .env | tail -n1 | cut -d= -f2- | sed -e "s/^[\"']//" -e "s/[\"']$//"; }
OLD_URL=$(cur FREE_PANEL_URL)
OLD_USER=$(cur FREE_PANEL_USERNAME)

echo "=== تغییر پنل / change panel ==="
echo "Enter = keep the current value"
read -rp  "Panel URL [$OLD_URL]: " PURL;  PURL=${PURL:-$OLD_URL}
read -rp  "Panel sudo username [$OLD_USER]: " PU; PU=${PU:-$OLD_USER}
read -rsp "Panel sudo password [keep current]: " PP; echo
[ -n "$PP" ] || PP=$(cur FREE_PANEL_PASSWORD)
[ -n "$PURL" ] && [ -n "$PU" ] && [ -n "$PP" ] || { echo "❌ URL, username and password are all needed"; exit 1; }

echo "== testing login..."
PURL="$PURL" PU="$PU" PP="$PP" python3 - <<'PY' || { echo "❌ nothing saved"; exit 1; }
import asyncio, os, sys
sys.path.insert(0, ".")
from panel import Panel
url = os.environ["PURL"].split("#")[0].rstrip("/")
if url.endswith("/dashboard"):
    url = url[:-len("/dashboard")]
async def main():
    p = Panel(url, os.environ["PU"], os.environ["PP"])
    await p._login()
    print("✅ login ok")
    try:
        print("✅ inbounds:", await p.inbounds())
    except Exception as e:
        print("⚠️ inbounds:", e)
try:
    asyncio.run(main())
except Exception as e:
    print("❌ login failed:", e)
    sys.exit(1)
PY

cp -p .env ".env.bak.$(date +%Y%m%d-%H%M%S)"
PURL="$PURL" PU="$PU" PP="$PP" python3 - <<'PY'
import os
new = {"FREE_PANEL_URL": os.environ["PURL"], "FREE_PANEL_USERNAME": os.environ["PU"], "FREE_PANEL_PASSWORD": os.environ["PP"]}
lines, seen = [], set()
for line in open(".env", encoding="utf-8").read().splitlines():
    k = line.split("=", 1)[0].strip()
    if k in new and "=" in line:
        if k in seen:
            continue
        line, _ = k + "=" + new[k], seen.add(k)
    lines.append(line)
lines += [k + "=" + v for k, v in new.items() if k not in seen]
tmp = ".env.tmp"
with open(tmp, "w", encoding="utf-8") as f:
    f.write("\n".join(lines) + "\n")
os.chmod(tmp, 0o600)
os.replace(tmp, ".env")
PY
echo "✅ saved (old file kept as .env.bak.*)"

systemctl restart freevpn-bot
sleep 2
systemctl is-active --quiet freevpn-bot && echo "✅ bot restarted" || { echo "❌ bot did not start:"; journalctl -u freevpn-bot -n 20 --no-pager; exit 1; }
python3 check.py || true
