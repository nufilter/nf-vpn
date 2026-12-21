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
# the file that builds the share links (v2ray.py in 0.8.x, share.py in some versions)
IN=""
for f in v2ray.py share.py; do
  docker exec "$M" sh -c "grep -q urlencode /code/app/subscription/$f 2>/dev/null && grep -q extra /code/app/subscription/$f" && { IN=/code/app/subscription/$f; break; }
done
[ -n "$IN" ] || IN=$(docker exec "$M" sh -c 'grep -l urlencode /code/app/subscription/*.py 2>/dev/null | head -1')
[ -n "$IN" ] || { echo "❌ فایل ساخت لینک‌ها توی کانتینر پیدا نشد؛ کاری انجام نشد"; exit 1; }
BN=$(basename $IN); ORIG=/var/lib/marzban/nf_$BN.orig; NEWF=/var/lib/marzban/nf_$BN
echo "📄 $IN"
grep -q "NF VPN patch" <(docker exec "$M" cat $IN) || docker exec "$M" cat $IN > $ORIG
[ -s $ORIG ] || { echo "❌ نسخه‌ی اصلی فایل در دسترس نیست"; exit 1; }
TS=$(date +%Y%m%d-%H%M%S); cp docker-compose.yml docker-compose.yml.bak-$TS
cp $ORIG $NEWF
cat >> $NEWF <<PY

# ---- NF VPN patch: no "extra" in share links; pinned certificate SHA-256 on TLS links ----
import urllib.parse as _nf_up
_NF_PCS = "$SHA"
def _nf_enc(q, *a, **kw):
    if isinstance(q, dict) and "type" in q:
        q = {k: v for k, v in q.items() if k != "extra" and not (k in ("fp", "headerType") and not v)}
        if _NF_PCS and q.get("security") == "tls" and "cloudfront.net" not in (str(q.get("host", "")) + str(q.get("sni", ""))).lower():
            q = {k: v for k, v in q.items() if k not in ("allowInsecure", "insecure")}
            q.update({"pcs": _NF_PCS, "insecure": "0", "allowInsecure": "0"})
    return _nf_up.urlencode(q, *a, **kw)
class _NFParse:
    def __getattr__(self, k):
        return _nf_enc if k == "urlencode" else getattr(_nf_up, k)
class _NFUrllib:
    parse = _NFParse()
    def __getattr__(self, k):
        import urllib as _u
        return getattr(_u, k)
for _nf_n, _nf_v in list(globals().items()):
    if _nf_v is _nf_up and not _nf_n.startswith("_nf"):
        globals()[_nf_n] = _NFParse()
    elif getattr(_nf_v, "__name__", "") == "urllib" and not _nf_n.startswith("_nf"):
        globals()[_nf_n] = _NFUrllib()
    elif _nf_v is _nf_up.urlencode and not _nf_n.startswith("_nf"):
        globals()[_nf_n] = _nf_enc
PY
MNT="$NEWF:$IN" python3 - <<'PY'
p = "docker-compose.yml"; s = open(p).read()
import os
line = os.environ["MNT"]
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
