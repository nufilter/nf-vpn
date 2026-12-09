#!/bin/bash
# NF VPN — panel share links without the "extra" part, with the certificate SHA-256 (pcs) on every TLS link, and the
# Fastly hosts' address set to one domain. Run on the Marzban server (pankanal):
#   bash <(curl -fsSL https://github.com/nufilter/nf-vpn/raw/server/tools/nf_links.sh)
set -e
cd /opt/marzban || { echo "❌ /opt/marzban نیست — این دستور رو روی سرور پنل (ilya) بزن"; exit 1; }
DEF_SHA=cd6e838b9bfe31cab8b3d5c858b0d6223fe84ece236c1fdb281be93c302e1e6e
read -rp "🔐 SHA-256 (Enter = $DEF_SHA ، بدون sha: -): " SHA </dev/tty || true
SHA=$(echo "${SHA:-$DEF_SHA}" | tr -d ' :' | tr 'A-F' 'a-f'); [ "$SHA" = "-" ] && SHA=""
[ -z "$SHA" ] || echo "$SHA" | grep -qE '^[0-9a-f]{64}(,[0-9a-f]{64})*$' || { echo "❌ SHA باید ۶۴ کاراکتر hex باشه"; exit 1; }
read -rp "🌐 آدرس همه‌ی کانفیگ‌های فستلی (Enter = ipfast.kingmna.com): " ADDR </dev/tty || true
ADDR=${ADDR:-ipfast.kingmna.com}

M=$(docker compose ps -q marzban 2>/dev/null | head -1); [ -n "$M" ] || M=$(docker ps -q --filter name=marzban | head -1)
DB=$(docker ps --format '{{.Names}}' | grep -iE 'mysql|mariadb' | head -1)
[ -n "$M" ] && [ -n "$DB" ] || { echo "❌ کانتینر مرزبان یا MySQL پیدا نشد"; exit 1; }
IN=/code/app/subscription/share.py
docker exec "$M" test -f $IN || { echo "❌ $IN توی کانتینر نیست (نسخه‌ی مرزبان فرق داره)"; exit 1; }
ORIG=/var/lib/marzban/nf_share.orig.py; NEWF=/var/lib/marzban/nf_share.py
grep -q "NF VPN patch" <(docker exec "$M" cat $IN) || docker exec "$M" cat $IN > $ORIG
grep -q "urlparse.urlencode" $ORIG || { echo "❌ ساختار share.py این نسخه آشنا نیست؛ کاری انجام نشد"; exit 1; }
TS=$(date +%Y%m%d-%H%M%S); cp docker-compose.yml docker-compose.yml.bak-$TS
cp $ORIG $NEWF
cat >> $NEWF <<PY

# ---- NF VPN patch: no "extra" in share links; pinned certificate SHA-256 on TLS links ----
import urllib.parse as _nf_up
_NF_PCS = "$SHA"
class _NFUrl:
    def __getattr__(self, k):
        return getattr(_nf_up, k)
    @staticmethod
    def urlencode(q, *a, **kw):
        if isinstance(q, dict) and "type" in q:
            q = {k: v for k, v in q.items() if k != "extra" and not (k in ("fp", "headerType") and not v)}
            if _NF_PCS and q.get("security") == "tls":
                q = {k: v for k, v in q.items() if k not in ("allowInsecure", "insecure")}
                q.update({"pcs": _NF_PCS, "insecure": "0", "allowInsecure": "0"})
        return _nf_up.urlencode(q, *a, **kw)
urlparse = _NFUrl()
PY
python3 - <<'PY'
p = "docker-compose.yml"; s = open(p).read()
line = "/var/lib/marzban/nf_share.py:/code/app/subscription/share.py"
if line not in s:
    lines = s.split("\n"); out = []; done = False; in_m = False
    for l in lines:
        st = l.strip()
        if l.startswith("  ") and not l.startswith("   ") and st.endswith(":"):
            in_m = st[:-1] == "marzban"
        out.append(l)
        if in_m and not done and st.startswith("- ") and "/var/lib/marzban" in st and "mysql" not in st:
            out.append(l[:len(l) - len(l.lstrip())] + "- " + line); done = True
    if not done:
        raise SystemExit("❌ بخش volumes مرزبان توی docker-compose.yml پیدا نشد")
    open(p, "w").write("\n".join(out))
PY
sql(){ docker exec -i "$DB" sh -c 'mysql -N -B -uroot -p"$MYSQL_ROOT_PASSWORD" marzban 2>/dev/null'; }
printf "UPDATE hosts SET address='%s' WHERE host LIKE '%%.global.ssl.fastly.net%%' OR sni LIKE '%%.global.ssl.fastly.net%%';\nSELECT CONCAT('🌐 کانفیگ‌های فستلی با آدرس %s: ', COUNT(*)) FROM hosts WHERE address='%s';\n" "$ADDR" "$ADDR" "$ADDR" | sql
docker compose up -d marzban >/dev/null 2>&1
sleep 8
M=$(docker compose ps -q marzban | head -1)
[ "$(docker inspect -f '{{.State.Running}}' "$M" 2>/dev/null)" = "true" ] && docker exec "$M" python -m py_compile $IN >/dev/null 2>&1 && echo "✅ تموم شد: extra حذف شد، sha اضافه شد، آدرس‌ها $ADDR شدن. لینک‌ها رو دوباره از پنل بگیر." || {
  echo "⚠️ پنل با تغییر راه نیفتاد؛ برمی‌گردونم"; cp docker-compose.yml.bak-$TS docker-compose.yml; docker compose up -d marzban; exit 1; }
echo "↩️ برگشت: cd /opt/marzban && cp docker-compose.yml.bak-$TS docker-compose.yml && docker compose up -d marzban"
