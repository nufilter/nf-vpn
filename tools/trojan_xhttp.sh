#!/bin/bash
# NF VPN — turns the panel's VLESS+XHTTP inbound into TROJAN+XHTTP (same port and path, so the Fastly services keep
# working), moves its hosts to the new inbound and gives every user a Trojan password. Backs everything up first.
# Run on the Marzban server (pankanal):  bash <(curl -fsSL https://github.com/nufilter/nf-vpn/raw/server/tools/trojan_xhttp.sh)
set -e
OLD="${OLD:-VLESS+XHTTP+NONE+80}"
NEW="${NEW:-TROJAN+XHTTP+NONE+80}"
cd /opt/marzban || { echo "❌ /opt/marzban نیست — این دستور رو روی سرور پنل (ilya) بزن"; exit 1; }
CFG=$(grep -E '^\s*XRAY_JSON\s*=' .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d ' "'"'"); CFG=${CFG:-/var/lib/marzban/xray_config.json}
case "$CFG" in /*) ;; *) CFG="/var/lib/marzban/${CFG#./}";; esac
[ -f "$CFG" ] || { echo "❌ فایل کانفیگ xray پیدا نشد: $CFG"; exit 1; }
DB=$(docker ps --format '{{.Names}}' | grep -iE 'mysql|mariadb' | head -1)
[ -n "$DB" ] || { echo "❌ کانتینر MySQL پیدا نشد"; exit 1; }
sql(){ docker exec -i "$DB" sh -c 'mysql -N -B -uroot -p"$MYSQL_ROOT_PASSWORD" marzban 2>/dev/null'; }
echo "SELECT 1;" | sql >/dev/null || { echo "❌ به MySQL وصل نشد"; exit 1; }

TS=$(date +%Y%m%d-%H%M%S)
cp "$CFG" "$CFG.bak-$TS"
docker exec "$DB" sh -c 'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction marzban 2>/dev/null' > "/root/marzban-backup-$TS.sql"
[ -s "/root/marzban-backup-$TS.sql" ] || { echo "❌ بکاپ دیتابیس نشد؛ کاری انجام نشد"; exit 1; }
echo "💾 بکاپ: $CFG.bak-$TS و /root/marzban-backup-$TS.sql"

LEFT=$(OLD="$OLD" NEW="$NEW" python3 - "$CFG" <<'PY'
import json, os, sys
p = sys.argv[1]; old, new = os.environ["OLD"], os.environ["NEW"]
c = json.load(open(p))
inb = c.get("inbounds") or []
i = next((x for x in inb if x.get("tag") == old), None)
if i is None:
    i = next((x for x in inb if x.get("protocol") == "vless" and (x.get("streamSettings") or {}).get("network") in ("xhttp", "splithttp")), None)
if i is None:
    if any(x.get("tag") == new for x in inb):
        sys.stderr.write("already\n"); print("ALREADY"); sys.exit(0)
    sys.stderr.write("❌ اینباند VLESS+XHTTP توی کانفیگ نیست\n"); sys.exit(3)
sys.stderr.write(f"🔁 {i.get('tag')} (پورت {i.get('port')}) ← {new}\n")
os.environ["OLD"] = i.get("tag")
i["tag"], i["protocol"], i["settings"] = new, "trojan", {"clients": []}
json.dump(c, open(p, "w"), indent=2, ensure_ascii=False)
left = sum(1 for x in inb if x.get("protocol") == "vless")
print(f"{left} {os.environ['OLD']}")
PY
)
[ "$LEFT" = "ALREADY" ] && echo "ℹ️ کانفیگ قبلاً عوض شده؛ فقط دیتابیس چک می‌شه" && LEFT="1 $OLD"
VL=${LEFT%% *}; OLD=${LEFT#* }

TROJ=$(echo "SHOW COLUMNS FROM proxies LIKE 'type';" | sql | grep -oiE "'trojan'" | head -1 | tr -d "'"); TROJ=${TROJ:-Trojan}
VLS=$(echo "SHOW COLUMNS FROM proxies LIKE 'type';" | sql | grep -oiE "'vless'" | head -1 | tr -d "'"); VLS=${VLS:-VLESS}
{
echo "INSERT IGNORE INTO inbounds(tag) VALUES('$NEW');"
echo "UPDATE hosts SET inbound_tag='$NEW' WHERE inbound_tag='$OLD';"
echo "DELETE FROM exclude_inbounds_association WHERE inbound_tag='$OLD';"
echo "INSERT INTO proxies(user_id, type, settings) SELECT u.id, '$TROJ', JSON_OBJECT('password', REPLACE(UUID(),'-',''), 'flow', '') FROM users u WHERE NOT EXISTS (SELECT 1 FROM proxies p WHERE p.user_id=u.id AND p.type='$TROJ');"
if [ "$VL" = "0" ]; then  # no VLESS inbound left: a VLESS proxy would make the panel refuse to edit the user
  echo "DELETE e FROM exclude_inbounds_association e JOIN proxies p ON p.id=e.proxy_id WHERE p.type='$VLS';"
  echo "DELETE FROM proxies WHERE type='$VLS';"
fi
echo "SELECT CONCAT('👥 کاربرها با تروجان: ', COUNT(*)) FROM proxies WHERE type='$TROJ';"
echo "SELECT CONCAT('🌐 هاست‌های اینباند جدید: ', COUNT(*)) FROM hosts WHERE inbound_tag='$NEW';"
} | sql

docker compose restart marzban >/dev/null 2>&1 || docker restart "$(docker ps --format '{{.Names}}' | grep -iE '^marzban' | grep -viE 'mysql|maria' | head -1)" >/dev/null
echo "✅ تموم شد. پنل دوباره راه‌اندازی شد و نودها کانفیگ جدید رو می‌گیرن (چند دقیقه)."
echo "↩️ برگشت: cp $CFG.bak-$TS $CFG && docker exec -i $DB sh -c 'mysql -uroot -p\"\$MYSQL_ROOT_PASSWORD\" marzban' < /root/marzban-backup-$TS.sql && docker compose restart marzban"
