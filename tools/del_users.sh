#!/bin/bash
# NF VPN — deletes ALL users of the Marzban panel on this server (admins, inbounds, hosts and nodes stay). Backs up first.
#   bash <(curl -fsSL https://github.com/nufilter/nf-vpn/raw/server/tools/del_users.sh)
set -e
cd /opt/marzban || { echo "❌ /opt/marzban نیست — این دستور رو روی سرور پنل بزن"; exit 1; }
DB=$(docker ps --format '{{.Names}}' | grep -iE 'mysql|mariadb' | head -1)
[ -n "$DB" ] || { echo "❌ کانتینر MySQL پیدا نشد"; exit 1; }
sql(){ docker exec -i "$DB" sh -c 'mysql -N -B -uroot -p"$MYSQL_ROOT_PASSWORD" marzban 2>/dev/null'; }
N=$(echo "SELECT COUNT(*) FROM users;" | sql) || { echo "❌ به MySQL وصل نشد"; exit 1; }
echo "👥 کاربرهای پنل: $N"
read -rp "⚠️ همه‌ی $N کاربر پاک بشن؟ برای تایید بنویس yes: " OK </dev/tty
[ "$OK" = "yes" ] || { echo "لغو شد؛ چیزی پاک نشد."; exit 0; }
TS=$(date +%Y%m%d-%H%M%S)
docker exec "$DB" sh -c 'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction marzban 2>/dev/null' > "/root/marzban-backup-$TS.sql"
[ -s "/root/marzban-backup-$TS.sql" ] || { echo "❌ بکاپ نشد؛ چیزی پاک نشد"; exit 1; }
echo "💾 بکاپ: /root/marzban-backup-$TS.sql"
TABLES=$(echo "SHOW TABLES;" | sql)
{
echo "SET FOREIGN_KEY_CHECKS=0;"
for t in exclude_inbounds_association proxies node_user_usages user_usage_logs notification_reminders next_plans; do
  echo "$TABLES" | grep -qx "$t" || continue
  if [ "$t" = exclude_inbounds_association ]; then echo "DELETE FROM $t;"; else echo "DELETE FROM $t;"; fi
done
echo "DELETE FROM users;"
echo "SET FOREIGN_KEY_CHECKS=1;"
echo "SELECT CONCAT('👥 کاربرهای باقی‌مونده: ', COUNT(*)) FROM users;"
} | sql
docker compose restart marzban >/dev/null 2>&1 || true
echo "✅ همه‌ی کاربرها پاک شدن و پنل ری‌استارت شد."
echo "↩️ برگشت: docker exec -i $DB sh -c 'mysql -uroot -p\"\$MYSQL_ROOT_PASSWORD\" marzban' < /root/marzban-backup-$TS.sql && cd /opt/marzban && docker compose restart marzban"
