"""NUFiLTER free VPN bot: gives the Android app and iPhone links, and lets the admins manage everything."""
import asyncio
import html
import re
import json
import logging
import os
import secrets
import shutil
import time

import config as C
import db
import freevpn
import proxies
import server
import stats
from tg import Bot, TgError, kb

log = logging.getLogger("bot")
bot = Bot(C.BOT_TOKEN) if C.BOT_TOKEN else None
pending = {}  # admin id -> setting key waiting for a text answer
BUILD_LOCK = asyncio.Lock()
TICKET = {}        # user id -> time they opened a ticket (their next messages go to the admins)
_ticket_rate = {}  # user id -> [timestamps]
NEWS_LOCK = asyncio.Lock()

FA_DIG = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def fa(x):
    return str(x).translate(FA_DIG)


def esc(t):
    return html.escape(str(t if t is not None else ""), quote=False)


def is_admin(uid):
    return uid in C.ADMIN_IDS


# editable settings: key -> (title, kind)
FIELDS = {
    "free_daily_gb": ("حجم روزانه‌ی اندروید (گیگ)", "num"),
    "free_ios_gb": ("حجم هر کانفیگ آیفون از ربات (گیگ)", "num"),
    "free_ip_limit": ("حداکثر دستگاه جدید از هر آی‌پی در روز", "int"),
    "free_location": ("متن لوکیشن", "text"),
    "free_announce": ("متن اطلاعیه (بالای اپ)", "text"),
    "free_channel": ("لینک کانال", "url"),
    "free_vip": ("لینک خرید اشتراک ویژه", "url"),
    "free_benefits": ("مزایای اشتراک ویژه (هر خط یه مورد)", "text"),
    "free_pcs": ("SHA-256 گواهی سرورها (pcs)", "text"),
    "free_web_gb": ("حجم هر کانفیگ مینی‌اپ (گیگ)", "num"),
    "free_cfg_days": ("مدت اعتبار کانفیگ آیفون و مینی‌اپ (روز)", "num"),
    "proxy_last_n": ("تعداد پیام‌های آخر هر کانال که برای پروکسی بررسی می‌شه", "int"),
    "free_web_ip_limit": ("حداکثر کانفیگ وب‌اپ از هر آی‌پی در روز", "int"),
    "free_popup": ("متن پاپ‌آپ اول برنامه", "text"),
    "free_safe_text": ("متن «چرا هشدار ناامن می‌ده» (start=safe)", "text"),
    "free_update_text": ("متن پاپ‌آپ آپدیت", "text"),
    "free_download_url": ("لینک دانلود اپ (برای اشتراک‌گذاری)", "url"),
    "free_don_rial": ("لینک پرداخت ریالی (درگاه ترونادو)", "url"),
    "free_don_trx": ("آدرس ولت ترون (TRX)", "wallet"),
    "free_don_usdt_trc20": ("آدرس ولت تتر TRC20", "wallet"),
    "free_don_ton": ("آدرس ولت تون (TON)", "wallet"),
    "free_don_usdt_bep20": ("آدرس ولت تتر BEP20", "wallet"),
    "free_support_url": ("لینک پشتیبانی (دکمه‌ی «حل نشد؟» توی گروه)", "url"),
}
import groupbot  # noqa: E402
for _k, _t in groupbot.TITLES.items():
    FIELDS[_k] = ("جواب گروه: " + _t, "text")


# ---------------- user side ----------------
def home_kb(uid):
    s = freevpn.settings()
    rows = []
    if db.get_setting("vpn_file_id"):
        rows.append([("🤖 دانلود اپ اندروید", "apk")])
    if C.public_base():
        rows.append([("🍏 برنامه‌ی آیفون (جدید)", C.public_base() + "/iphone/")])
    rows.append([("🍏 آیفون / بقیه‌ی گوشی‌ها", "ios")])
    if db.get_setting("win_path") and C.public_base():
        rows.append([("💻 ویندوز ۱۰ و ۱۱", C.public_base() + "/download/windows")] +
                    ([("💻 ویندوز ۷ و ۸", C.public_base() + "/download/windows7")] if db.get_setting("win7_path") else []))
    rows.append([("🆕 تازه‌های برنامه", "nw:0")])
    rows.append([("📚 آموزش", "h:g"), ("❓ سؤالات متداول", "h:f")])
    rows.append([("🎫 پشتیبانی (تیکت)", "tk"), ("✈️ کانال ما", s["channel"])])
    if is_admin(uid):
        rows.append([("⚙️ مدیریت", "adm")])
    return kb(rows)


def home_text():
    s = freevpn.settings()
    t = ("🆓 <b>فیلترشکن رایگان نوفیلتر</b>\n\n"
         f"📍 لوکیشن: {esc(s['location'])}\n"
         f"🤖 اندروید: هر روز <b>{fa(s['daily_gb'])} گیگ</b>\n"
         f"🍏 آیفون: کانفیگ <b>{fa(s['ios_gb'])} گیگی</b> با <b>{fa(days_txt())} روز</b> اعتبار\n"
         "حجم اندروید هر روز خودکار شارژ می‌شه.\n\n"
         "🤖 <b>اندروید:</b> اپ رو نصب کن و فقط دکمه‌ی وسط رو بزن.\n"
         "🍏 <b>آیفون:</b> لینک اختصاصیت رو بگیر و توی Happ یا V2Box Pro وارد کن.")
    if s["announce"]:
        t = f"📢 {esc(s['announce'])}\n\n" + t
    if not s["enabled"]:
        t += "\n\n⚠️ سرویس رایگان فعلاً غیرفعاله."
    return t


async def send_home(chat_id, uid):
    await bot.send(chat_id, home_text(), home_kb(uid))


async def send_apk(chat_id):
    fid = db.get_setting("vpn_file_id")
    if not fid:
        await bot.send(chat_id, "اپ اندروید هنوز آماده نشده؛ کمی بعد دوباره سر بزن.")
        return
    vn = db.get_setting("vpn_version", "1")
    await bot.send_document(chat_id, file_id=fid, caption=apk_caption(vn), kb=await apk_kb())


async def apk_kb(extra=None):
    """Buttons under the APK file: why the install warning appears (+ optional extra rows)."""
    import webfree
    me = webfree.BOT_USERNAME
    if not me:
        try:
            me = (await bot.call("getMe")).get("username", "")
        except TgError:
            me = ""
    rows = [[("🛡 چرا هشدار ناامن می‌ده؟", f"https://t.me/{me}?start=safe")]] if me else []
    if db.get_setting("win_path") and C.public_base():
        rows.append([("💻 ویندوز ۱۰ و ۱۱", C.public_base() + "/download/windows")] +
                    ([("💻 ویندوز ۷ و ۸", C.public_base() + "/download/windows7")] if db.get_setting("win7_path") else []))
    return kb(rows + (extra or [])) if rows or extra else None


def apk_caption(vn):
    s = freevpn.settings()
    return (f"🤖 <b>{esc(C.APP_NAME)}</b> — نسخه‌ی {fa(vn)}\n\n"
            "۱. فایل رو نصب کن (اندروید ۵ به بالا).\n"
            "۲. اپ رو باز کن و دکمه‌ی وسط رو بزن.\n"
            "۳. بار اول اجازه‌ی VPN رو تأیید کن.\n\n"
            "⚠️ <b>اگه موقع نصب هشدار «برنامه‌ی ناامن» دیدی:</b>\n"
            "این هشدار برای هر برنامه‌ای که از گوگل‌پلی نصب نشه میاد. روی «جزئیات بیشتر / More details» "
            "و بعد «نصب در هر صورت / Install anyway» بزن. دلیلش رو با دکمه‌ی «🛡 چرا هشدار می‌ده؟» بخون.\n\n"
            f"هر روز {fa(s['daily_gb'])} گیگ رایگان 🎁"
            + (f"\n\n📥 لینک دانلود برای دوستات:\n{esc(server.download_url())}" if server.download_url() else ""))


IOS_GUIDE = """📲 <b>چطوری اضافه‌شون کنم؟</b>

<b>۱.</b> اپ <b>Happ</b> یا <b>V2Box Pro</b> رو از اپ‌استور نصب کن.
<b>۲.</b> روی کادر کانفیگ‌ها بزن تا <b>همه‌شون با هم</b> کپی بشن.
<b>۳.</b> توی <b>Happ</b>: دکمه‌ی <b>+</b> ← <b>Paste from clipboard</b>
     توی <b>V2Box Pro</b>: بخش <b>Configs</b> ← <b>+</b> ← <b>Import from clipboard</b>
<b>۴.</b> هر کدوم که پینگ بهتری داشت رو انتخاب کن و اتصال رو بزن ✅

━━━━━━━━━━━━━━
⚠️ <b>خیلی مهم: اپت باید آپدیت باشه!</b>

کانفیگ‌های ما برای امنیت بیشتر با <b>اثر انگشت گواهی (SHA-256)</b> قفل شدن تا کسی نتونه وسط راه اتصالت رو شنود یا جعل کنه 🔐
فقط <b>آخرین نسخه‌ی Happ و V2Box Pro</b> این قابلیت رو دارن.

❌ اگه اپت قدیمیه، یا از Streisand، V2Box معمولی، Shadowrocket و بقیه استفاده می‌کنی، کانفیگ <b>اضافه می‌شه ولی وصل نمی‌شه</b> (خطای Failed یا پینگ ‎-1).
✅ راه‌حل: برو توی <b>App Store ← پروفایلت ← Updates</b> و Happ رو آپدیت کن، بعد کانفیگ‌ها رو دوباره اضافه کن.

━━━━━━━━━━━━━━
⏳ هر کانفیگ <b>{days} روز</b> اعتبار و <b>{gb} گیگ</b> حجم داره و <b>شارژ نمی‌شه</b>. بعد از {days} روز خودکار پاک می‌شه؛ اون موقع دوباره بیا همین‌جا، کانفیگ‌های قدیمی رو پاک کن و کانفیگ‌های جدید رو اضافه کن.
🙋 مشکلی داشتی؟ دکمه‌ی «🎫 پشتیبانی» رو بزن."""


def days_txt():
    d = freevpn.config_days()
    return int(d) if d == int(d) else d


def remain_txt(expire):
    s = max(0, int(expire - time.time()))
    d, h, m = s // 86400, s // 3600 % 24, s // 60 % 60
    return fa((f"{d} روز و " if d else "") + (f"{h} ساعت" if h else f"{m} دقیقه"))


async def send_ios(chat_id, uid):
    s = freevpn.settings()
    note = await bot.send(chat_id, "⏳ در حال ساخت کانفیگ‌های اختصاصی تو…")
    code, d = await freevpn.config_for_telegram(uid)
    try:
        await bot.call("deleteMessage", chat_id=chat_id, message_id=note["message_id"])
    except TgError:
        pass
    if code != 200:
        await bot.send(chat_id, "❌ " + esc(d.get("error", "الان ممکن نیست؛ کمی بعد دوباره امتحان کن")),
                       kb([[("🔄 دوباره", "ios")], [("🎫 پشتیبانی", "tk")]]))
        return
    used, lim = d.get("used", 0), d.get("limit", 1) or 1
    left = max(0, lim - used) / 1024 ** 3
    links = [l for l in (d.get("links") or []) if l][:8]
    t = [f"🍏 <b>کانفیگ‌های رایگان آیفون</b> — {esc(s['location'])}",
         f"📦 حجم باقی‌مونده: <b>{fa(round(left, 2))}</b> از {fa(s['ios_gb'])} گیگ"]
    if d.get("expire"):
        t.append(f"⏳ اعتبار: <b>{remain_txt(d['expire'])}</b> دیگه")
    if d.get("status") == "limited" or left <= 0:
        t.append("⛔️ حجم این کانفیگ تموم شده؛ بعد از پایان اعتبارش دوباره بیا و کانفیگ جدید بگیر.")
    if links:
        t += ["", f"🔑 <b>{fa(len(links))} کانفیگ</b> — روی کادر زیر بزن تا <b>همه با هم</b> کپی بشن 👇",
              "<pre>" + esc("\n".join(links)) + "</pre>"]
    else:
        t += ["", "❌ الان کانفیگی آماده نیست؛ چند دقیقه دیگه دوباره بزن."]
    body = "\n".join(t)
    if len(body) > 4000:  # too long for one message: split the block
        await bot.send(chat_id, "\n".join(t[:-1]))
        half = (len(links) + 1) // 2
        for part in (links[:half], links[half:]):
            await bot.send(chat_id, "<pre>" + esc("\n".join(part)) + "</pre>")
    else:
        await bot.send(chat_id, body)
    rows = ([[("🍏 برنامه‌ی NF VPN آیفون (جدید)", C.public_base() + "/iphone/")]] if C.public_base() else []) + \
           [[("📲 Happ", "https://apps.apple.com/app/id6504287215"), ("📲 V2Box Pro", "https://apps.apple.com/app/id6756966178")],
            [("🔑 کانفیگ‌ها تک‌تک", "links"), ("🔄 کانفیگ دوباره", "ios")],
            [("🎫 پشتیبانی", "tk"), ("✈️ کانال ما", s["channel"])], [("🏠 منو", "home")]]
    await bot.send(chat_id, IOS_GUIDE.replace("{days}", fa(days_txt())).replace("{gb}", fa(s["ios_gb"])), kb(rows))


async def _me():
    import webfree
    if not webfree.BOT_USERNAME:
        try:
            webfree.BOT_USERNAME = (await bot.call("getMe")).get("username", "")
        except TgError:
            pass
    return webfree.BOT_USERNAME


async def help_menu(chat_id, kind, edit_id=None):
    import helpdocs
    me = await _me()
    if kind == "f":
        items = [(f["q"], f"h:f:{f['id']}") for f in helpdocs.faq(me)]
        text = "❓ <b>سؤالات متداول</b>\n\nسؤالت رو از لیست زیر انتخاب کن 👇"
    else:
        items = [(f"{g['icon']} {g['title']}", f"h:g:{g['id']}") for g in helpdocs.guides(me)]
        text = "📚 <b>آموزش‌ها</b>\n\nآموزش دستگاه یا بخشی که می‌خوای رو انتخاب کن 👇"
    rows = [[it] for it in items]
    if C.public_base():
        rows.append([("📖 نسخه‌ی کامل با جستجو (مینی‌اپ)", ("webapp", C.public_base() + "/help#" + ("faq" if kind == "f" else "guides")))])
    rows.append([("📚 آموزش" if kind == "f" else "❓ سؤالات متداول", "h:g" if kind == "f" else "h:f"), ("🏠 منو", "home")])
    if edit_id:
        await bot.edit(chat_id, edit_id, text, kb(rows))
    else:
        await bot.send(chat_id, text, kb(rows))


async def help_item(chat_id, kind, item_id, edit_id=None):
    import helpdocs
    me = await _me()
    if kind == "f":
        it = next((f for f in helpdocs.faq(me) if f["id"] == item_id), None)
        text = it and f"❓ <b>{esc(it['q'])}</b>\n\n{it['a']}"
    else:
        it = next((g for g in helpdocs.guides(me) if g["id"] == item_id), None)
        text = it and f"{it['icon']} <b>{esc(it['title'])}</b>\n\n{it['body']}"
    if not it:
        await help_menu(chat_id, kind, edit_id)
        return
    rows = []
    if item_id in ("ios_bot", "ios_fail", "ios_apk", "v2box"):
        rows.append([("🍏 گرفتن کانفیگ آیفون", "ios")])
    if item_id in ("and", "update", "warning", "malware"):
        rows.append([("🤖 دانلود اپ اندروید", "apk")])
    if item_id in ("ios_web", "pc", "proxy") and C.public_base():
        rows.append([("🌐 باز کردن مینی‌اپ", C.public_base() + "/")])
    rows.append([("🎫 هنوز سؤال دارم", "tk")])
    rows.append([("⬅️ برگشت به لیست", "h:" + kind), ("🏠 منو", "home")])
    if edit_id:
        await bot.edit(chat_id, edit_id, text, kb(rows))
    else:
        await bot.send(chat_id, text, kb(rows))


async def ticket_start(chat_id, uid):
    TICKET[uid] = time.time()
    await bot.send(chat_id, "🎫 <b>پشتیبانی</b>\n\n"
                   "سؤال یا مشکلت رو همین‌جا بنویس و بفرست؛ می‌تونی <b>عکس، اسکرین‌شات یا ویس</b> هم بفرستی 📸\n\n"
                   "🍏 اگه آیفون داری بگو از چه اپی استفاده می‌کنی (Happ یا V2Box Pro) و اسکرین‌شات خطا رو بفرست.\n"
                   "🤖 اگه اندروید داری، از منوی برنامه «گزارش اتصال» رو کپی کن و بفرست.\n\n"
                   "جواب پشتیبانی همین‌جا توی ربات برات میاد 💬",
                   kb([[("❌ لغو", "home")]]))


async def ticket_message(m, chat_id, uid):
    now = time.time()
    rate = [x for x in _ticket_rate.get(uid, []) if now - x < 600]
    if len(rate) >= 15:
        await bot.send(chat_id, "⏳ پیام‌هات رسیده؛ لطفاً تا جواب پشتیبانی کمی صبر کن 🙏")
        return
    rate.append(now)
    _ticket_rate[uid] = rate
    frm = m.get("from") or {}
    name = esc((frm.get("first_name", "") + " " + frm.get("last_name", "")).strip() or "کاربر")
    user = f" @{esc(frm['username'])}" if frm.get("username") else ""
    sent = 0
    for a in C.ADMIN_IDS:
        try:
            head = await bot.call("sendMessage", chat_id=a, parse_mode="HTML",
                                  text=f"🎫 <b>تیکت جدید</b> از <a href=\"tg://user?id={uid}\">{name}</a>{user} — <code>{uid}</code>\n↩️ برای جواب روی پیام زیر (یا همین) ریپلای کن.")
            cp = await bot.call("copyMessage", chat_id=a, from_chat_id=chat_id, message_id=m["message_id"])
            db.support_map_add(a, head["message_id"], f"tk:{uid}")
            db.support_map_add(a, cp["message_id"], f"tk:{uid}")
            sent += 1
        except TgError as e:
            log.warning("ticket to %s: %s", a, e)
    if sent:
        db.count_inc("tickets")
        await bot.send(chat_id, "✅ پیامت به پشتیبانی رسید. به‌زودی جوابت همین‌جا میاد 🙏\nاگه چیز دیگه‌ای هم هست بفرست.",
                       kb([[("🏠 تموم شد، برگرد به منو", "home")]]), reply_to_message_id=m["message_id"])
    else:
        await bot.send(chat_id, "❌ الان ارسال نشد؛ کمی بعد دوباره امتحان کن.")


async def ticket_reply(m, admin_chat, user_id):
    try:
        await bot.call("sendMessage", chat_id=user_id, text="📩 <b>پاسخ پشتیبانی:</b>", parse_mode="HTML")
        await bot.call("copyMessage", chat_id=user_id, from_chat_id=admin_chat, message_id=m["message_id"],
                       reply_markup=kb([[("✍️ جواب دادن", "tk"), ("🏠 منو", "home")]]))
        await bot.send(admin_chat, "✅ جوابت برای کاربر فرستاده شد.", reply_to_message_id=m["message_id"])
    except TgError as e:
        await bot.send(admin_chat, "❌ نرسید: " + esc(e) + ("\n(احتمالاً ربات رو بلاک کرده)" if "blocked" in str(e) else ""))


async def send_links(chat_id, uid):
    code, d = await freevpn.config_for_telegram(uid)
    links = (d.get("links") or [])[:6] if code == 200 else []
    if not links:
        await bot.send(chat_id, "❌ " + esc(d.get("error", "کانفیگی پیدا نشد")))
        return
    await bot.send(chat_id, "🔑 روی هر کانفیگ بزن تا کپی بشه:\n\n" + "\n\n".join(f"<code>{esc(l)}</code>" for l in links))


async def send_benefits(chat_id):
    s = freevpn.settings()
    t = "💎 <b>مزایای اشتراک ویژه</b>\n\n" + "\n".join(esc(b) for b in s["benefits"])
    await bot.send(chat_id, t, kb([[("⭐ خرید اشتراک ویژه", s["vip"])], [("🏠 منو", "home")]]))


SAFE_TEXT = """🛡 <b>چرا موقع نصب NF VPN گوشی هشدار «برنامه‌ی ناامن» می‌ده؟</b>

این هشدار رو <b>Google Play Protect</b> نشون می‌ده، یعنی سیستم امنیتی خود اندروید. دلیلش اینه که:

1️⃣ <b>برنامه از گوگل‌پلی نصب نمی‌شه.</b> گوگل هر برنامه‌ای رو که از بیرون فروشگاه خودش نصب بشه و قبلاً ندیده باشه، «ناشناس» حساب می‌کنه. فرقی نمی‌کنه چه برنامه‌ای باشه.

2️⃣ <b>برنامه تازه منتشر شده.</b> هنوز تعداد نصبش کمه و گوگل سابقه‌ای ازش نداره. هر چی بیشتر نصب بشه، این هشدار کمتر می‌شه.

3️⃣ <b>فیلترشکنه.</b> برنامه‌های VPN برای کار کردن باید اجازه‌ی مدیریت اتصال اینترنت رو بگیرن. گوگل این دسترسی رو حساس می‌دونه و برای برنامه‌های ناشناس بیشتر سخت‌گیری می‌کنه.

🔸 اپ ما از گوگل‌پلی منتشر نمی‌شه، چون ساختن حساب توسعه‌دهنده و انتشار توی گوگل‌پلی از ایران به‌خاطر تحریم عملاً ممکن نیست.

━━━━━━━━━━━━━━
✅ <b>چطوری نصبش کنم؟</b>
وقتی هشدار اومد:
• روی <b>«جزئیات بیشتر» / More details</b> بزن
• بعد <b>«نصب در هر صورت» / Install anyway</b> رو بزن

اگه گزینه‌ی <b>«اسکن برنامه» / Scan app</b> اومد، می‌تونی بزنی تا گوگل بررسیش کنه و بعد نصب کنی.

━━━━━━━━━━━━━━
⚠️ <b>خیلی مهم:</b> برنامه رو <b>فقط</b> از لینک رسمی خودمون یا کانال دانلود کنید. نسخه‌ای که کس دیگه‌ای جای دیگه پخش کنه ممکنه دستکاری شده باشه و ما مسئولش نیستیم."""


async def send_safe(chat_id):
    text = db.get_setting("free_safe_text", "") or SAFE_TEXT
    rows = []
    if server.download_url():
        rows.append([("📥 دانلود اپ از لینک رسمی", server.download_url())])
    rows.append([("✈️ کانال ما", freevpn.settings()["channel"])])
    await bot.send(chat_id, text, kb(rows))


# ---------------- admin side ----------------
def admin_text():
    s = freevpn.settings()
    st = db.free_stats()
    vn = db.get_setting("vpn_version")
    lines = [
        "⚙️ <b>مدیریت فیلترشکن رایگان</b>", "",
        f"وضعیت: {'🟢 روشن' if s['enabled'] else '🔴 خاموش'}",
        f"پنل: {esc(freevpn.FREE.host) if freevpn.FREE else '❌ تنظیم نشده'}",
        f"آدرس سرور ربات: {esc(C.public_base() or '❌ PUBLIC_HOST تنظیم نشده')}",
        f"اپ اندروید: {('نسخه‌ی ' + fa(vn)) if vn else 'هنوز ساخته نشده'}", "",
        f"🤖 اندروید: {fa(s['daily_gb'])} گیگ در روز | 🍏 آیفون: {fa(s['ios_gb'])} گیگ",
        f"🔒 حداکثر {fa(s['ip_limit'])} دستگاه جدید از هر آی‌پی در روز",
        f"📍 لوکیشن: {esc(s['location'])}",
        f"📢 اطلاعیه: {esc(s['announce']) or '—'}",
        f"✈️ کانال: {esc(s['channel'])}",
        join_summary(),
        f"🔐 pcs: <code>{esc(s['pcs'][:16])}…</code>" if s["pcs"] else "🔐 pcs: —", "",
        f"📊 دستگاه‌ها — اندروید: {fa(st['android'])} (فعال امروز {fa(st['android_active'])}، جدید {fa(st['android_new'])})",
        f"آیفون: {fa(st['ios'])} (فعال امروز {fa(st['ios_active'])}، جدید {fa(st['ios_new'])}) | کاربرای ربات: {fa(st['bot_users'])}",
        f"🌐 وب‌اپ آیفون/کامپیوتر: {fa(_web_today())} کانفیگ امروز — {esc(C.public_base() + '/')}",
        f"🛡 لینک توضیح هشدار نصب: https://t.me/{esc(webfree_bot())}?start=safe",
    ]
    return "\n".join(lines)


def webfree_bot():
    import webfree
    return webfree.BOT_USERNAME or "YourBot"


def _web_today():
    import webfree
    return db.web_count(webfree.today())


def admin_kb():
    s = freevpn.settings()
    return kb([
        [("🔴 خاموش کردن سرویس" if s["enabled"] else "🟢 روشن کردن سرویس", "a:tog")],
        [("🤖 حجم اندروید", "a:set:free_daily_gb"), ("🍏 حجم آیفون", "a:set:free_ios_gb")],
        [("🔒 محدودیت آی‌پی", "a:set:free_ip_limit"), ("📍 لوکیشن", "a:set:free_location")],
        [("📢 اطلاعیه", "a:set:free_announce"), ("💎 مزایا", "a:set:free_benefits")],
        [("✈️ لینک کانال", "a:set:free_channel"), ("🛰 پروکسی تلگرام", "a:px")],
        [("🔐 SHA-256 گواهی (pcs)", "a:set:free_pcs"), ("🔗 لینک دانلود", "a:set:free_download_url")],
        [("💬 پاپ‌آپ شروع", "a:set:free_popup"), ("⬆️ پاپ‌آپ آپدیت", "a:set:free_update_text")],
        [("🛡 متن هشدار نصب", "a:set:free_safe_text")],
        [("❤️ ولت‌ها و درگاه حمایت", "a:don")],
        [("🌐 حجم وب‌اپ", "a:set:free_web_gb"), ("🌐 محدودیت آی‌پی وب‌اپ", "a:set:free_web_ip_limit")],
        [("⏳ مدت اعتبار کانفیگ آیفون/مینی‌اپ", "a:set:free_cfg_days")],
        [("📢 عضویت اجباری (کانال‌ها)", "a:jc"), ("🎭 استیکر پیام‌ها", "a:stk")],
        [("📊 آمار کامل", "a:st"), ("🔨 ساخت اپ اندروید", "a:build")],
        [("🪟 ساخت نسخه‌ی ویندوز", "a:wbuild")],
        [("🔔 ارسال اعلان به گوشی‌ها", "a:ntf"), ("🗑 حذف آخرین اعلان", "a:ntfdel")],
        [("📣 پیام همگانی", "a:bc:copy"), ("↪️ فوروارد همگانی", "a:bc:fwd")],
        [("📰 تغییرات (مینی‌اپ news)", "a:cl"), ("👥 ربات گروه کامنت‌ها", "a:grp")],
        [("🖼 عکس شروع برنامه", "a:pimg"), ("🏞 پس‌زمینه‌های برنامه", "a:bg")],
        [("📡 اسکنر IP تمیز", "a:scan"), ("⭐ اشتراک پولی", "a:vip")],
        [("🛠 جمنای، تبلیغات، اینستا + پشتیبان پنل‌ها", "a:fix")],
        [("📤 فرستادن اپ توی کانال", "a:post"), ("🧹 پاک‌سازی دستگاه‌های قدیمی", "a:clean")],
        [("🔄 به‌روزرسانی", "adm"), ("🏠 منو", "home")],
    ])


async def admin_cb(chat_id, uid, msg_id, act):
    if act in ("st", "st:r"):
        if act == "st:r" or time.time() - stats._last["at"] > 120:
            await stats.collect()
        await bot.send(chat_id, stats.report(), kb([[("📅 ترافیک روزانه", "a:st:d"), ("🔄 به‌روزرسانی", "a:st:r")], [("⬅️ برگشت", "adm")]]))
        return
    elif act == "st:d":
        await bot.send(chat_id, stats.traffic_table(14), kb([[("📊 آمار کامل", "a:st")]]))
        return
    elif act == "ntf":
        pending[uid] = "__notify"
        await bot.send(chat_id, "🔔 <b>اعلان جدید</b>\n\nمتن اعلان رو بفرست:\n• <b>خط اول</b> = عنوان\n• بقیه‌ی خط‌ها = متن\n"
                                "• اگه یه خط فقط یه لینک باشه (https://…)، با زدن اعلان همون باز می‌شه.\n\n"
                                "اعلان روی همه‌ی گوشی‌هایی که اپ رو دارن نشون داده می‌شه (معمولاً تا ۱۵ دقیقه). برای لغو /cancel")
        return
    elif act == "ntfdel":
        last = db.notice_last()
        if last:
            db.notice_delete(last["id"])
            await bot.send(chat_id, "🗑 اعلان «" + esc(last["title"]) + "» حذف شد (گوشی‌هایی که هنوز نگرفتنش، دیگه نمی‌گیرن).")
        else:
            await bot.send(chat_id, "اعلانی نیست.")
        return
    elif act == "fj":
        db.set_setting("free_force_join", "0" if db.get_setting("free_force_join", "1") == "1" else "1")
        await join_admin(chat_id)
        return
    elif act in ("bc:copy", "bc:fwd"):
        if BROADCAST["running"]:
            await bot.send(chat_id, "⏳ یه ارسال همگانی در جریانه؛ صبر کن تموم بشه.", kb([[("⛔️ توقف ارسال", "a:bc:stop")]]))
            return
        pending[uid] = "__bc_" + act[3:]
        await bot.send(chat_id, ("📣 <b>پیام همگانی</b>\nپیامی که می‌خوای برای همه‌ی کاربرهای ربات فرستاده بشه رو بفرست "
                                 "(متن، عکس، ویدیو، فایل… هر چی). بدون اسم فرستنده فرستاده می‌شه."
                                 if act == "bc:copy" else
                                 "↪️ <b>فوروارد همگانی</b>\nپیامی که می‌خوای فوروارد بشه رو همین‌جا فوروارد کن (مثلاً یه پست از کانالت). "
                                 "با اسم منبعش برای همه فوروارد می‌شه.") +
                       f"\n\nتعداد کاربرها: {fa(len(db.all_user_ids()))} — برای لغو /cancel")
        return
    elif act == "bc:go":
        d = _bc_draft.pop(uid, None)
        if not d:
            await bot.send(chat_id, "پیامی آماده‌ی ارسال نیست.")
            return
        if BROADCAST["running"]:
            await bot.send(chat_id, "⏳ یه ارسال دیگه در جریانه.")
            return
        asyncio.create_task(broadcast_task(chat_id, *d))
        return
    elif act == "bc:cancel":
        _bc_draft.pop(uid, None)
        await bot.send(chat_id, "❌ لغو شد.")
        return
    elif act == "bc:stop":
        BROADCAST["stop"] = True
        await bot.send(chat_id, "⛔️ در حال توقف…")
        return
    elif act == "cl" or act.startswith("cl:del:"):
        if act.startswith("cl:del:"):
            db.news_delete(int(act[7:]))
        await changelog_admin(chat_id)
        return
    elif act in ("pimg", "pimg:del", "pimg:new"):
        import popimg
        if act == "pimg:del":
            popimg.remove()
        if act == "pimg:new":
            pending[uid] = "__pimg"
            await bot.send(chat_id, "🖼 عکس جدید رو بفرست (به شکل عکس یا فایل). برای لغو /cancel")
            return
        name = popimg.current()
        t = ("🖼 <b>عکس شروع برنامه</b>\n\nهر بار که کاربر برنامه رو باز می‌کنه، بعد از صفحه‌ی شروع این عکس نشون داده می‌شه "
             "(مثلاً تبریک مناسبت‌ها). با یه لمس بسته می‌شه.\n\n" + ("وضعیت: ✅ فعال" if name else "وضعیت: ❌ عکسی تنظیم نشده"))
        rows = [[("📤 عکس جدید", "a:pimg:new")]] + ([[("🗑 حذف عکس (دیگه نشون نده)", "a:pimg:del")]] if name else []) + [[("⬅️ برگشت", "adm")]]
        if name:
            try:
                with open(os.path.join(popimg.DIR, name), "rb") as f:
                    await bot.call("sendPhoto", chat_id=chat_id, caption=t, parse_mode="HTML", reply_markup=kb(rows),
                                   files={"photo": (name, f.read(), "image/jpeg")})
                return
            except Exception as e:
                log.info("popimg preview: %s", e)
        await bot.send(chat_id, t, kb(rows))
        return
    elif act == "vip" or act.startswith("vip:"):
        if act in ("vip:url", "vip:text"):
            pending[uid] = "__vipurl" if act == "vip:url" else "__viptext"
            await bot.send(chat_id, "🔗 لینک دکمه‌ی «خرید کانفیگ اختصاصی» رو بفرست (مثلاً <code>https://t.me/nufilter_vip_bot</code>).\n\nبرای لغو /cancel"
                           if act == "vip:url" else
                           "⭐ متن مزایا رو بفرست؛ <b>هر خط یه مزیت</b>، اول هر خط یه ایموجی بذار. مثلاً:\n\n"
                           "🚀 سرعت بالاتر روی سرورهای اختصاصی\n📦 حجم بیشتر، بدون محدودیت روزانه\n🛟 پشتیبانی اختصاصی\n\n"
                           "برای برگشت به متن پیش‌فرض بفرست: <code>پیش‌فرض</code>\nبرای لغو /cancel")
            return
        url = db.get_setting("vip_url", "") or "https://t.me/nufilter_vip_bot"
        txt = db.get_setting("vip_text", "")
        await bot.send(chat_id, "⭐ <b>اشتراک پولی</b> (بخش «اشتراک من» توی برنامه)\n\n🔗 لینک دکمه‌ی خرید: " + esc(url) +
                       "\n\n📋 مزایا:\n" + (esc(txt) if txt else "<i>متن پیش‌فرض برنامه</i>"),
                       kb([[("🔗 تغییر لینک", "a:vip:url"), ("📋 تغییر مزایا", "a:vip:text")], [("⬅️ برگشت", "adm")]]))
        return
    elif act == "fix" or act.startswith("fix:"):
        import mcihosts, panelfix
        pl = mcihosts.panels()

        def pname(i):
            return "پنل %d (<code>%s</code>)" % (i + 1, esc(pl[i][0]))
        if act in ("fix:go", "fix:rsall") or act.startswith("fix:rs:"):
            if act == "fix:go":
                q = ("🛠 روی <b>همه‌ی پنل‌ها</b> (%d تا) اعمال بشه؟\n\nاول از هر پنل پشتیبان گرفته می‌شه. بعد: گوگل/جمنای و اینستاگرام از WARP، "
                     "تبلیغات و ردیاب‌ها بسته، sniffing روشن. هسته‌ی Xray و نودها چند ثانیه ری‌استارت می‌شن. اگه هسته یا نودی بالا نیاد، "
                     "خودش برمی‌گرده به پشتیبان.") % len(pl)
                yes = "a:fix:goyes"
            elif act == "fix:rsall":
                q, yes = "↩️ <b>همه‌ی پنل‌ها</b> برگردن به پشتیبان اولیه (کانفیگ هسته و هاست‌ها، دقیقاً همون حالتی که قبل از تغییرات ربات بود)؟", "a:fix:rsyes:all"
            else:
                i = int(act.rsplit(":", 1)[1])
                q, yes = "↩️ " + pname(i) + " برگرده به پشتیبان اولیه (کانفیگ هسته و هاست‌ها)؟", "a:fix:rsyes:%d" % i
            await bot.send(chat_id, q, kb([[("✅ آره", yes)], [("❌ نه", "a:fix")]]))
            return
        if act == "fix:auto":
            db.set_setting("fix_auto", "0" if db.get_setting("fix_auto", "1") != "0" else "1")
        if act == "fix:bk":
            out = []
            for i, (name, p) in enumerate(pl):
                try:
                    path = await panelfix.backup(p)
                    out.append("✅ " + pname(i))
                    for a in C.ADMIN_IDS:
                        try:
                            await bot.send_document(a, path, filename=os.path.basename(path), caption="💾 پشتیبان " + esc(name))
                        except Exception:
                            pass
                except Exception as e:
                    out.append("❌ " + pname(i) + ": " + esc(str(e)[:200]))
            await bot.send(chat_id, "💾 <b>پشتیبان</b>\n" + "\n".join(out or ["هیچ پنلی نیست."]), kb([[("⬅️ برگشت", "a:fix")]]))
            return
        if act == "fix:goyes":
            await bot.send(chat_id, "⏳ دارم انجام می‌دم؛ هر پنل حدود یه دقیقه طول می‌کشه…")
            out = []
            for i, (name, p) in enumerate(pl):
                try:
                    ok, why = await panelfix.apply(p)
                    out.append(("✅ " if ok else "⚠️ ") + pname(i) + ("" if ok else ": " + esc(why)))
                except Exception as e:
                    out.append("❌ " + pname(i) + ": " + esc(str(e)[:200]))
            await bot.send(chat_id, "🛠 <b>نتیجه</b>\n" + "\n".join(out or ["هیچ پنلی نیست."]), kb([[("⬅️ برگشت", "a:fix")]]))
            return
        if act.startswith("fix:rsyes:"):
            w = act.rsplit(":", 1)[1]
            idx = range(len(pl)) if w == "all" else [int(w)]
            await bot.send(chat_id, "⏳ دارم برمی‌گردونم…")
            out = []
            for i in idx:
                if i >= len(pl):
                    continue
                name, p = pl[i]
                _, data = panelfix.base_backup(p.url)
                if not data:
                    out.append("❌ " + pname(i) + ": پشتیبانی نداره")
                    continue
                try:
                    _, nodes = await panelfix.health(p)
                except Exception:
                    nodes = {}
                try:
                    await panelfix.restore(p, data)
                    bad = await panelfix._wait_ok(p, nodes)
                    out.append(("✅ " if not bad else "⚠️ ") + pname(i) + ("" if not bad else ": " + esc(bad)))
                except Exception as e:
                    out.append("❌ " + pname(i) + ": " + esc(str(e)[:200]))
            await bot.send(chat_id, "↩️ <b>برگردوندن به پشتیبان اولیه</b>\n" + "\n".join(out), kb([[("⬅️ برگشت", "a:fix")]]))
            return
        t = ("🛠 <b>جمنای، کپچا، تبلیغات، اینستا</b>\n\n"
             "• گوگل و جمنای (و کپچای گوگل) از Cloudflare WARP\n• اینستاگرام از WARP (مشکل بی‌صدا بودن کلیپ‌ها)\n"
             "• بستن سرورهای تبلیغات و ردیاب (تبلیغ صوتی اسپاتیفای و ساندکلاد، تبلیغات گوگل)\n"
             "• قبل از هر تغییر پشتیبان گرفته می‌شه؛ «پشتیبان اولیه» حالتِ قبل از اولین تغییر رباته و هیچ‌وقت پاک نمی‌شه.\n"
             "• اعمال خودکار (یه بار برای هر پنل، پنل‌های جدید هم): " + ("✅ روشن" if db.get_setting("fix_auto", "1") != "0" else "⏸ خاموش") + "\n")
        for i, (name, p) in enumerate(pl):
            path, data = panelfix.base_backup(p.url)
            t += "\n🖥 " + pname(i) + " — " + (("💾 پشتیبان اولیه: " + time.strftime("%Y-%m-%d %H:%M", time.localtime(data["at"]))) if data else "بدون پشتیبان")
        if not pl:
            t += "\n❌ هیچ پنلی نیست (پنل‌ها از منوی اسکنر ← کانفیگ‌های فستلی همراه اول اضافه می‌شن)."
        rows = [[("💾 پشتیبان‌گیری از همه", "a:fix:bk")], [("🛠 اعمال روی همه‌ی پنل‌ها", "a:fix:go")],
                [("⏸ خاموش کردن اعمال خودکار" if db.get_setting("fix_auto", "1") != "0" else "▶️ روشن کردن اعمال خودکار", "a:fix:auto")]]
        rows += [[("↩️ برگردوندن پنل %d به پشتیبان اولیه" % (i + 1), "a:fix:rs:%d" % i)] for i in range(len(pl)) if panelfix.base_backup(pl[i][1].url)[1]]
        if len(pl) > 1:
            rows.append([("↩️ برگردوندن همه به پشتیبان اولیه", "a:fix:rsall")])
        rows.append([("⬅️ برگشت", "adm")])
        await bot.send(chat_id, t, kb(rows))
        return
    elif act == "scan" or act.startswith("scan:"):
        import scanner
        if act == "scan:mci" or act.startswith("scan:mci"):
            import mcihosts
            if act == "scan:mcion":
                db.set_setting("mci_hosts_enabled", "0" if mcihosts.enabled() else "1")
            if act == "scan:mciadd":
                if len(mcihosts.extra_panels()) >= mcihosts.MAX_EXTRA:
                    await bot.send(chat_id, "❌ بیشتر از این نمی‌شه پنل اضافه کرد؛ اول یکی رو حذف کن.", kb([[("⬅️ برگشت", "a:scan:mci")]]))
                    return
                pending[uid] = "__mcipanel"
                await bot.send(chat_id, "➕ <b>افزودن پنل مرزبان</b>\n\nسه خط بفرست (آدرس، یوزرنیم و پسورد ادمین <b>sudo</b>):\n\n"
                                        "<code>https://panel2.example.com/dashboard\nadmin\npassword</code>\n\n"
                                        "🔒 پیامت بعد از خوندن پاک می‌شه. برای لغو /cancel")
                return
            if act.startswith("scan:mcidel:"):
                mcihosts.remove_panel(int(act.rsplit(":", 1)[1] or -1))
            note = ""
            if act == "scan:mciips":
                import cfdns
                ips, res = await mcihosts.put_ips(cfdns.name())
                note = ("\n\n↩️ <b>IPها برگشتن روی کانفیگ‌ها</b> (به‌جای <code>" + esc(cfdns.name()) + "</code>):\n" + "\n".join(
                    "🖥 %s: %s" % (esc(n), ("✅ %d هاست" % x if x else "✔️ هاستی روی دامنه نبود") if isinstance(x, int) else "❌ " + esc(x))
                    for n, x in res)) if ips else "\n\n⚠️ هنوز IP 90.98 از اسکن‌های همراه اول نیومده؛ چیزی عوض نشد."
            if act == "scan:mcirun":
                try:
                    st, res = await mcihosts.update(force=True)
                    note = "\n\n" + _mci_text(st, res, True)
                except Exception as e:
                    note = "\n\n❌ " + esc(str(e)[:300])
            try:
                pl, picked = await mcihosts.status()
                t = ("📶 <b>کانفیگ‌های فستلی همراه اول</b> — " + ("✅ روشن" if mcihosts.enabled() else "⏸ خاموش") + "\n\n"
                     "بعد از هر اسکن فستلیِ همراه اول، از ۴ اسکن آخر، ۲ IP اولِ لیستِ هر کدوم (فقط رنج <code>90.98</code>) "
                     "می‌شینه جای آدرس هاست‌هایی از Host Settings <b>همه‌ی پنل‌ها</b> که آدرسشون یه IP با <code>90.98</code> هست (هر پنل تا ۸ تا).\n")
                if not pl:
                    t += "\n❌ هیچ پنلی تنظیم نشده."
                for k, (name, sl) in enumerate(pl):
                    t += "\n🖥 <b>پنل %d</b> — <code>%s</code>%s\n" % (k + 1, esc(name), " (.env)" if k == 0 and freevpn.FREE else "")
                    if isinstance(sl, str):
                        t += "   ❌ " + esc(sl) + "\n"
                    elif not sl:
                        t += "   ⚠️ هاست فستلی‌ای (آدرس 90.98.x.x یا ساب‌دامین) پیدا نشد.\n"
                    else:
                        t += "\n".join("   %d. %s — <code>%s</code>" % (i + 1, esc(r), a) for i, (r, a) in enumerate(sl)) + "\n"
                t += ("\n<b>IPهای انتخاب‌شده از اسکن‌ها:</b>\n" +
                      ("\n".join("<code>%s</code>" % ip for ip in picked) or "هنوز اسکن همراه اولی با IP 90.98 نیومده.") + note)
            except Exception as e:
                t = "📶 <b>کانفیگ‌های فستلی همراه اول</b>\n\n❌ " + esc(str(e)[:300]) + note
            if len(t) > 4000:
                t = t[:3990] + "…"
            off = 1 if freevpn.FREE else 0
            rows = [[("🔄 آپدیت همین الان", "a:scan:mcirun")], [("↩️ برگردوندن ۸ IP به‌جای ساب‌دامین", "a:scan:mciips")],
                    [("➕ افزودن پنل", "a:scan:mciadd")]]
            rows += [[("🗑 حذف پنل %d (%s)" % (i + 1 + off, mcihosts.urlparse(p["url"]).hostname), "a:scan:mcidel:%d" % i)]
                     for i, p in enumerate(mcihosts.extra_panels())]
            rows += [[("⏸ خاموش کردن" if mcihosts.enabled() else "▶️ روشن کردن", "a:scan:mcion")], [("⬅️ اسکنر", "a:scan")]]
            await bot.send(chat_id, t, kb(rows))
            return
        asks = {"scan:cf": ("__scancf", "☁️ لینک کانفیگ <b>کلودفلر</b> رو بفرست (vless / vmess / trojan).\n"
                                         "اسکنر کلودفلر با این کانفیگ IPها رو واقعاً تست می‌کنه. کاربرها فقط «کانفیگ NF VPN» می‌بینن، خود کانفیگ نشون داده نمی‌شه.\n\nبرای لغو /cancel"),
                "scan:dom": ("__scandom", "🌐 دامنه‌ای که توی کانفیگ‌هات جای IP تمیز نشسته رو بفرست (الان: <code>" + esc(scanner.domain()) + "</code>).\n"
                                          "وقتی کاربر «جایگزینی» رو می‌زنه، این دامنه توی همه‌ی کانفیگ‌ها با IPهای تمیز عوض می‌شه.\n\nبرای لغو /cancel"),
                "scan:n": ("__scann", "🔢 چند تا از بهترین IPها جایگزین بشن؟ یه عدد بین ۱ تا ۱۰ بفرست (الان: " + str(scanner.count()) + ").\n"
                                      "هر کانفیگ به همین تعداد نسخه با IPهای مختلف تبدیل می‌شه.\n\nبرای لغو /cancel")}
        if act in asks:
            pending[uid] = asks[act][0]
            await bot.send(chat_id, asks[act][1])
            return
        if act == "scan:cfdel":
            db.set_setting("scan_cf", "")
        if act in ("scan:cftok", "scan:cfname"):
            import cfdns
            pending[uid] = "__cftok" if act == "scan:cftok" else "__cfname"
            await bot.send(chat_id, (
                "🔑 <b>توکن API کلودفلر</b> رو بفرست.\n\nساختنش: dash.cloudflare.com ← My Profile ← API Tokens ← Create Token ← قالب "
                "<b>Edit zone DNS</b> ← توی Zone Resources دامنه‌ی <b>خودت</b> رو انتخاب کن ← Create.\n\n"
                "🔒 پیامت بعد از خوندن پاک می‌شه. برای لغو /cancel") if act == "scan:cftok" else (
                "🌐 اسم دامنه‌ای که IPها پشتش قرار بگیرن رو بفرست (الان: <code>" + esc(cfdns.name()) + "</code>).\n\nبرای لغو /cancel"))
            return
        if act == "scan:cfmode":
            db.set_setting("cf_dns_mode", "asn" if db.get_setting("cf_dns_mode", "mci") != "asn" else "mci")
        if act == "scan:cfsync":
            import cfdns
            try:
                st, added, removed = await cfdns.sync_mci(force=True)
                t = _dns_text(st, added, removed)
            except Exception as e:
                t = "❌ " + esc(str(e)[:300])
            await bot.send(chat_id, t, kb([[("🔍 وضعیت DNS", "a:scan:dns")], [("⬅️ اسکنر", "a:scan")]]))
            return
        if act == "scan:cfon":
            db.set_setting("cf_dns_on", "0" if db.get_setting("cf_dns_on", "1") != "0" else "1")
        if act == "scan:dns":
            import cfdns
            ok, res = await cfdns.check()
            if not ok:
                t = "🌐 <b>DNS خودکار</b>\n\n❌ " + esc(str(res))
            else:
                t = "🌐 <b>" + esc(cfdns.name()) + "</b> الان پشت این IPهاست:\n\n"
                for r in res:
                    c = r.get("comment") or ""
                    who = ("📶 " + esc(c.split(" ", 1)[1] if " " in c else c) + " (" + c.split(" ")[0].replace(cfdns.TAG, "AS") + ")") if c.startswith(cfdns.TAG) else "✋ دستی (ربات بهش دست نمی‌زنه)"
                    t += "<code>" + r.get("content", "") + "</code> — " + who + ("" if not r.get("proxied") else " ⚠️ پروکسی روشنه") + "\n"
                if not res:
                    t += "فعلاً هیچ رکوردی نیست؛ با اولین نتیجه‌ی اسکن ساخته می‌شه."
            await bot.send(chat_id, t, kb([[("🔄 به‌روزرسانی", "a:scan:dns")], [("⬅️ اسکنر", "a:scan")]]))
            return
        if act == "scan:ntf":
            db.set_setting("scan_notify", "0" if db.get_setting("scan_notify", "1") != "0" else "1")
        if act == "scan:rep":
            groups = db.clean_summary(3)
            t = "📊 <b>IPهای تمیزی که کاربرها پیدا کردن</b> (۳ روز اخیر)\n"
            if not groups:
                t += "\nهنوز گزارشی نیومده. وقتی کاربری با اسکنر IP تمیز پیدا کنه، اینجا دسته‌بندی‌شده نشون داده می‌شه."
            last = None
            for kind, asn, isp, reports, people, top in groups:
                if kind != last:
                    t += "\n━━━━━━━━━━\n<b>" + scanner.KIND_FA.get(kind, kind) + "</b>\n"
                    last = kind
                t += "\n📶 <b>" + esc(scanner.isp_name(asn, isp)) + "</b>" + (" (AS%d)" % asn if asn else "") + " — %d نفر\n" % people
                t += "\n".join("   <code>%s</code>  %sms  👥%d" % (ip, ping, n) for ip, n, ping in top) + "\n"
                if len(t) > 3600:
                    t += "\n…"
                    break
            await bot.send(chat_id, t, kb([[("🔄 به‌روزرسانی", "a:scan:rep")], [("⬅️ اسکنر", "a:scan")]]))
            return
        cf = scanner.cf_config()
        t = ("📡 <b>اسکنر IP تمیز</b>\n\n"
             "☁️ کانفیگ کلودفلر: " + ("✅ تنظیم شده (<code>" + esc(cf.split("://")[0]) + "://…</code>)" if cf else "❌ تنظیم نشده — کاربرها فقط با کانفیگ شخصی می‌تونن کلودفلر رو اسکن کنن") + "\n"
             "⚡ کانفیگ فستلی: از کانفیگ‌های خود برنامه (اونایی که آدرسشون <code>" + esc(scanner.domain()) + "</code> هست)\n"
             "🌐 دامنه‌ی IP تمیز: <code>" + esc(scanner.domain()) + "</code>\n"
             "🔢 تعداد IP برای جایگزینی: " + str(scanner.count()) + "\n"
             "🔔 ارسال IPهای تمیز پیدا‌شده برای شما: " + ("خاموش" if db.get_setting("scan_notify", "1") == "0" else "روشن") + "\n\n"
             "🌐 <b>DNS خودکار</b> (" + ("۱۰ IP فستلیِ 90.98 همراه اول: ۲ تای اولِ ۵ اسکن آخر" if db.get_setting("cf_dns_mode", "mci") != "asn" else "بهترین IP فستلی هر اپراتور") +
             " پشت <code>" + esc(__import__("cfdns").name()) + "</code>، بدون پروکسی): " +
             ("❌ توکن کلودفلر تنظیم نشده" if not __import__("cfdns").token() else "⏸ خاموش" if db.get_setting("cf_dns_on", "1") == "0" else "✅ روشن"))
        rows = [[("☁️ تنظیم کانفیگ کلودفلر", "a:scan:cf")]]
        if cf:
            rows.append([("🗑 حذف کانفیگ کلودفلر", "a:scan:cfdel")])
        rows += [[("🌐 تغییر دامنه", "a:scan:dom"), ("🔢 تعداد IP", "a:scan:n")],
                 [("📊 IPهای تمیز کاربرها", "a:scan:rep")],
                 [("📶 کانفیگ‌های فستلی همراه اول (پنل)", "a:scan:mci")],
                 [("🔑 توکن کلودفلر", "a:scan:cftok"), ("🌐 دامنه‌ی DNS", "a:scan:cfname")],
                 [("🔍 وضعیت DNS", "a:scan:dns"), ("⏸ خاموش کردن DNS" if db.get_setting("cf_dns_on", "1") != "0" else "▶️ روشن کردن DNS", "a:scan:cfon")],
                 [("🎯 حالت DNS: " + ("۱۰ IP همراه اول" if db.get_setting("cf_dns_mode", "mci") != "asn" else "هر اپراتور یکی"), "a:scan:cfmode"),
                  ("🔄 همگام‌سازی DNS", "a:scan:cfsync")],
                 [("🔕 خاموش کردن گزارش‌ها" if db.get_setting("scan_notify", "1") != "0" else "🔔 روشن کردن گزارش‌ها", "a:scan:ntf")],
                 [("⬅️ برگشت", "adm")]]
        await bot.send(chat_id, t, kb(rows))
        return
    elif act == "bg" or act.startswith("bg:"):
        import bgs
        if act.startswith("bg:del:"):
            bgs.remove(act[7:])
        if act == "bg:new":
            pending[uid] = "__bg"
            await bot.send(chat_id, "🏞 <b>پس‌زمینه‌ی جدید</b>\n\nعکس رو بفرست (به شکل عکس، نه فایل) و توی <b>کپشن</b> اسمش رو بنویس.\n"
                                    "• اول کپشن <code>ماشین:</code> بنویسی ← دسته‌ی ماشین‌ها (مثلاً <code>ماشین: بنز قرمز</code>)\n"
                                    "• <code>طبیعت:</code> ← دسته‌ی طبیعت\n• بدون این‌ها ← دسته‌ی «دیگه»\n\n"
                                    "💡 عکس عمودی (مثل والپیپر گوشی) قشنگ‌تر درمیاد. برای لغو /cancel")
            return
        lst = bgs.all_items()
        t = ("🏞 <b>پس‌زمینه‌های برنامه</b>\n\nکاربرها از «تنظیمات ← پس‌زمینه» یکی رو انتخاب می‌کنن (یا عکس گالری خودشون رو).\n"
             "الان " + str(len(lst)) + " تا هست. روی 🗑 بزنی حذف می‌شه.")
        rows = [[("➕ افزودن پس‌زمینه", "a:bg:new")]]
        for b in lst[:40]:
            rows.append([("🗑 " + ("🚗 " if b.get("cat") == "car" else "🌿 " if b.get("cat") == "nature" else "🖼 ") + b["name"], "a:bg:del:" + b["id"])])
        rows.append([("⬅️ برگشت", "adm")])
        await bot.send(chat_id, t, kb(rows))
        return
    elif act in ("grp", "grp:tog"):
        if act == "grp:tog":
            db.set_setting("grp_on", "0" if groupbot.enabled() else "1")
        await group_admin(chat_id)
        return
    elif act == "cl:new":
        pending[uid] = "__cl_text"
        await bot.send(chat_id, "➕ <b>تغییر جدید</b>\n\nمتنش رو بفرست:\n• <b>خط اول</b> = عنوان (مثلاً «⚡️ نسخه‌ی ۲٫۱: سرعت بیشتر»)\n• بقیه‌ی خط‌ها = توضیحات\n\nبرای لغو /cancel")
        return
    elif act == "nw":
        await news_admin(chat_id)
        return
    elif act == "nw:new":
        pending[uid] = "__news"
        _news_draft[uid] = []
        await bot.send(chat_id, "✏️ پیام‌های خبر رو یکی‌یکی بفرست (متن، عکس، آلبوم…). وقتی تموم شد /done بزن. برای لغو /cancel")
        return
    elif act == "nw:view":
        await send_news(chat_id)
        return
    elif act == "nw:del":
        db.set_setting("news_msgs", "[]")
        await news_admin(chat_id)
        return
    elif act == "stk":
        await sticker_admin(chat_id)
        return
    elif act == "stk:tog":
        if not sticker_ids() and db.get_setting("sticker_on", "0") != "1":
            await bot.send(chat_id, "اول یه پک استیکر انتخاب کن.")
        else:
            db.set_setting("sticker_on", "0" if db.get_setting("sticker_on", "0") == "1" else "1")
        await sticker_admin(chat_id)
        return
    elif act == "stk:set":
        pending[uid] = "__sticker"
        await bot.send(chat_id, "🎭 یه استیکر از پکی که می‌خوای برام بفرست (یا لینک پک، مثل <code>https://t.me/addstickers/NAME</code>). برای لغو /cancel")
        return
    elif act == "jc":
        await join_admin(chat_id)
        return
    elif act == "jc:add":
        pending[uid] = "__jc_add"
        await bot.send(chat_id, "➕ کانال رو بفرست:\n• کانال عمومی: <code>@NUFiLTER</code> یا لینکش\n"
                                "• کانال خصوصی: آیدی عددی + لینک دعوت، مثلاً\n<code>-1001234567890 https://t.me/+AbCdEf</code>\n\n"
                                "یادت نره ربات رو توی کانال ادمین کنی. برای لغو /cancel")
        return
    elif act.startswith("jc:del:"):
        chs = join_channels()
        i = int(act[7:])
        if 0 <= i < len(chs):
            chs.pop(i)
            set_join_channels(chs)
        await join_admin(chat_id)
        return
    elif act == "tog":
        db.set_setting("free_enabled", "0" if freevpn.settings()["enabled"] else "1")
    elif act.startswith("set:"):
        key = act[4:]
        if key not in FIELDS:
            return
        title, _ = FIELDS[key]
        cur = db.get_setting(key, "")
        if key == "free_benefits" and not cur:
            cur = freevpn.DEFAULT_BENEFITS
        if key == "free_popup" and db.get_setting(key) is None:
            cur = server.DEFAULT_POPUP
        if key in groupbot.DEFAULTS and not cur:
            cur = groupbot.DEFAULTS[key]
        if key == "free_update_text" and not cur:
            cur = server.DEFAULT_UPDATE_TEXT
        if key == "free_download_url" and not cur:
            cur = server.download_url()
        pending[uid] = key
        await bot.send(chat_id, f"✏️ <b>{esc(title)}</b>\n\nمقدار فعلی:\n<code>{esc(cur) or '—'}</code>\n\n"
                                "مقدار جدید رو بفرست. برای برگشت به پیش‌فرض یا خالی کردن، فقط <code>-</code> بفرست. "
                                "برای لغو /cancel")
        return
    elif act == "build":
        if BUILD_LOCK.locked():
            await bot.send(chat_id, "⏳ ساخت اپ از قبل در جریانه؛ صبر کن تموم بشه.")
            return
        asyncio.create_task(build_task(chat_id))
        return
    elif act == "wbuild":
        if BUILD_LOCK.locked():
            await bot.send(chat_id, "⏳ ساخت اپ از قبل در جریانه؛ صبر کن تموم بشه.")
            return
        asyncio.create_task(win_task(chat_id))
        return
    elif act == "post":
        await post_to_channel(chat_id)
        return
    elif act == "px" or act.startswith("px:"):
        if act == "px:run":
            await bot.send(chat_id, "⏳ در حال استخراج پروکسی از کانال‌ها…")
            found, new, errors, report = await proxies.collect()
            await bot.send(chat_id, f"✅ {fa(found)} پروکسی پیدا شد، {fa(new)} تا جدید.\n\n" + esc("\n".join(report[:30]) or "کانالی نیست"))
        elif act == "px:add":
            pending[uid] = "__px_add"
            await bot.send(chat_id, "➕ آیدی یا لینک کانال‌ها رو بفرست (هر خط یکی)، مثلاً:\n<code>@ProxyMTProto</code>\n"
                                    "کانال باید عمومی باشه. برای لغو /cancel")
            return
        elif act.startswith("px:del:"):
            proxies.set_channels([c for c in proxies.channels() if c != act[7:]])
        chs = proxies.channels()
        t = ["🛰 <b>استخراج پروکسی تلگرام</b>", "",
             f"کانال‌ها: {fa(len(chs))} | پروکسی‌ها: {fa(db.proxy_count())} (سالم از سرور: {fa(db.proxy_alive_count())})",
             f"هر ۱۰ دقیقه {fa(proxies.per_channel())} پیام آخر هر کانال بررسی می‌شه؛ هر لینک پروکسی (حتی لینکی که روی کلمه‌ی «پروکسی» گذاشته شده) "
             "استخراج و تست می‌شه و برای اپ فرستاده می‌شه. اپ هم روی گوشی کاربر دوباره پینگشون رو می‌گیره.", ""]
        t += [f"• @{esc(c)}" for c in chs] or ["هنوز کانالی اضافه نشده."]
        rows = [[("➕ افزودن کانال", "a:px:add"), ("🔄 استخراج الان", "a:px:run")], [("🔢 تعداد پیام‌های بررسی‌شده", "a:set:proxy_last_n")]]
        rows += [[("❌ حذف @" + c, "a:px:del:" + c)] for c in chs[:40]]
        rows.append([("⬅️ برگشت", "adm")])
        await bot.send(chat_id, "\n".join(t), kb(rows))
        return
    elif act == "don":
        names = [("free_don_rial", "﷼ حمایت ریالی (ترونادو)"), ("free_don_trx", "🔴 ترون TRX"), ("free_don_usdt_trc20", "🟢 تتر TRC20"),
                 ("free_don_ton", "🔵 تون TON"), ("free_don_usdt_bep20", "🟡 تتر BEP20")]
        lines = ["❤️ <b>روش‌های حمایت توی اپ</b>", "روی هر کدوم بزن تا عوضش کنی. خالی = توی اپ «به‌زودی» نشون داده می‌شه.", ""]
        for k, t in names:
            v = db.get_setting(k, "")
            lines.append(f"{t}:\n<code>{esc(v)}</code>" if v else f"{t}: —")
        await bot.send(chat_id, "\n".join(lines), kb([[(t, "a:set:" + k)] for k, t in names] + [[("⬅️ برگشت", "adm")]]))
        return
    elif act == "clean":
        n = await freevpn.cleanup()
        await bot.send(chat_id, f"🧹 {fa(n)} دستگاه که ۳۰ روز سر نزده بودن پاک شدن.")
    await bot.edit(chat_id, msg_id, admin_text(), admin_kb())


async def admin_text_input(chat_id, uid, text):
    key = pending.pop(uid)
    title, kind = FIELDS[key]
    text = text.strip()
    if text == "-":
        db.set_setting(key, "")
        await bot.send(chat_id, "✅ پاپ‌آپ شروع خاموش شد." if key == "free_popup" else f"✅ «{esc(title)}» به پیش‌فرض برگشت.")
        await bot.send(chat_id, admin_text(), admin_kb())
        return
    if kind in ("num", "int"):
        t = text.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٫", "0123456789."))
        try:
            v = float(t) if kind == "num" else int(t)
            if v <= 0 or v > 1000:
                raise ValueError
        except ValueError:
            pending[uid] = key
            await bot.send(chat_id, "❌ یه عدد مثبت بفرست (مثلاً 1 یا 0.5).")
            return
        text = str(v)
    if kind == "wallet":
        text = text.strip()
        if " " in text or len(text) < 20 or len(text) > 120:
            pending[uid] = key
            await bot.send(chat_id, "❌ آدرس ولت درست به نظر نمی‌رسه؛ فقط خود آدرس رو بفرست (بدون فاصله).")
            return
    if kind == "url" and not text.startswith(("https://", "http://", "tg://")):
        pending[uid] = key
        await bot.send(chat_id, "❌ لینک باید با https:// شروع بشه (مثلاً https://t.me/NUFiLTER).")
        return
    db.set_setting(key, text)
    await bot.send(chat_id, f"✅ «{esc(title)}» ذخیره شد.")
    await bot.send(chat_id, admin_text(), admin_kb())


async def build_task(chat_id):
    import vpn_build
    async with BUILD_LOCK:
        if not C.PUBLIC_HOST:
            await bot.send(chat_id, "⚠️ اول PUBLIC_HOST رو توی فایل .env بنویس (دامنه‌ای که به این سرور اشاره می‌کنه) و ربات رو ری‌استارت کن.")
            return
        if not freevpn.FREE:
            await bot.send(chat_id, "⚠️ یوزر و پسورد پنل رایگان توی .env نیست؛ بدون اون اپ کانفیگی نمی‌گیره.")
            return
        vc = int(db.get_setting("vpn_version_code", "0") or 0) + 1
        vn = f"1.{vc}"
        ks_pass = db.get_setting("apk_ks_pass")
        if not ks_pass:
            ks_pass = secrets.token_urlsafe(18)
            db.set_setting("apk_ks_pass", ks_pass)
        note = await bot.send(chat_id, f"🔨 در حال ساخت اپ نسخه‌ی {fa(vn)}…\n"
                                       "بار اول ابزار اندروید و هسته‌ی Xray هم دانلود می‌شن؛ ممکنه تا ۲۰ دقیقه طول بکشه.")
        t0 = time.time()
        try:
            apk, logtxt = await vpn_build.build(C.APP_PACKAGE, C.APP_NAME, C.PUBLIC_HOST, C.PORT, C.CERT_PATH,
                                                server._page("vpnui.html"), vc, vn, ks_pass)
        except Exception as e:
            log.exception("build")
            apk, logtxt = None, repr(e)
        if not apk:
            path = os.path.join(C.DATA_DIR, "build.log")
            with open(path, "w", encoding="utf-8") as f:
                f.write(logtxt)
            await bot.send(chat_id, "❌ ساخت اپ انجام نشد. آخر گزارش:\n<pre>" + esc(logtxt[-3200:]) + "</pre>\n\n"
                                    "گزارش کامل توی <code>" + esc(path) + "</code> ذخیره شد. همین پیام رو برای پشتیبانی فنی بفرست.")
            return
        keep = os.path.join(C.DATA_DIR, f"NF-VPN-{vn}.apk")
        shutil.copy(apk, keep)
        old = db.get_setting("apk_path")
        msg = await bot.send_document(chat_id, path=keep, filename=f"NF-VPN-{vn}.apk",
                                      caption=f"✅ ساخته شد ({fa(int(time.time() - t0))} ثانیه)\n\n" + apk_caption(vn),
                                      kb=kb([[("📤 فرستادن توی کانال", "a:post")]]))
        db.set_setting("vpn_version_code", vc)
        db.set_setting("vpn_version", vn)
        db.set_setting("vpn_file_id", msg["document"]["file_id"])
        db.set_setting("apk_path", keep)
        if old and old != keep and os.path.exists(old):
            os.remove(old)
        try:
            await bot.call("deleteMessage", chat_id=chat_id, message_id=note["message_id"])
        except TgError:
            pass
        await win_build(chat_id, vc, vn)


async def win_task(chat_id):
    async with BUILD_LOCK:
        vc = int(db.get_setting("vpn_version_code", "0") or 0)
        if not vc or not C.PUBLIC_HOST:
            await bot.send(chat_id, "⚠️ اول یه بار اپ اندروید رو بساز؛ نسخه‌ی ویندوز همون شماره‌ی نسخه رو می‌گیره.")
            return
        await win_build(chat_id, vc, db.get_setting("vpn_version", f"1.{vc}"))


async def win_build(chat_id, vc, vn):
    """The Windows zip (same version number as the Android app). Failing here never affects the Android build."""
    import winbuild
    note = await bot.send(chat_id, f"🪟 در حال ساخت نسخه‌ی ویندوز {fa(vn)}…")
    try:
        paths, logtxt = await winbuild.build(C.APP_NAME, C.PUBLIC_HOST, C.PORT, C.CERT_PATH, server._page("vpnui.html"), vc, vn)
    except Exception as e:
        log.exception("win build")
        paths, logtxt = {}, repr(e)
    try:
        await bot.call("deleteMessage", chat_id=chat_id, message_id=note["message_id"])
    except TgError:
        pass
    if not paths:
        await bot.send(chat_id, "❌ نسخه‌ی ویندوز ساخته نشد:\n<pre>" + esc(logtxt[-2500:]) + "</pre>")
        return
    base = C.public_base()
    names = {"win": ("win_path", "ویندوز ۱۰ و ۱۱", "/download/windows"), "win7": ("win7_path", "ویندوز ۷ و ۸", "/download/windows7")}
    for target, path in paths.items():
        key, label, route = names[target]
        old = db.get_setting(key)
        db.set_setting(key, path)
        if old and old != path and os.path.exists(old):
            os.remove(old)
        link = base + route if base else ""
        try:
            await bot.send_document(chat_id, path=path, filename=os.path.basename(path),
                                    caption=f"🪟 فایل نصبی {label} — نسخه‌ی {fa(vn)} ✅\n\nلینک دانلود برای کاربرا:\n{esc(link)}")
        except TgError as e:
            await bot.send(chat_id, f"🪟 فایل نصبی {label} ساخته شد ✅ (ارسال در تلگرام نشد: {esc(e)})\n\nلینک دانلود:\n{esc(link)}")
    db.set_setting("win_version", vn)
    if len(paths) < 2:
        await bot.send(chat_id, "⚠️ بخشی ساخته نشد:\n<pre>" + esc(logtxt[-1500:]) + "</pre>")


async def post_to_channel(chat_id):
    fid = db.get_setting("vpn_file_id")
    if not fid:
        await bot.send(chat_id, "اول اپ رو بساز.")
        return
    if not C.CHANNEL_ID:
        await bot.send(chat_id, "CHANNEL_ID توی .env تنظیم نشده.")
        return
    me = (await bot.call("getMe")).get("username", "")
    try:
        await bot.send_document(C.CHANNEL_ID, file_id=fid, caption=apk_caption(db.get_setting("vpn_version", "1")),
                                kb=await apk_kb([[("🍏 آیفون و کامپیوتر", C.public_base() + "/")]] if C.public_base() else None))
        await bot.send(chat_id, f"✅ اپ توی {esc(C.CHANNEL_ID)} گذاشته شد.")
    except TgError as e:
        await bot.send(chat_id, "❌ نشد: " + esc(e) + "\n\nربات باید توی کانال ادمین باشه و اجازه‌ی ارسال پیام داشته باشه.")


# ---------------- dispatch ----------------
async def on_message(m):
    chat_id, uid = m["chat"]["id"], m.get("from", {}).get("id", 0)
    if m["chat"].get("type") in ("group", "supergroup"):
        await on_group_message(m)
        return
    if m["chat"].get("type") != "private":
        return
    text = m.get("text") or ""
    db.touch_user(uid)
    db.seen("bot", uid)
    if not await join_gate(chat_id, uid, text):
        return
    if uid in TICKET and not text.startswith("/") and not (is_admin(uid) and m.get("reply_to_message")):
        await ticket_message(m, chat_id, uid)
        return
    if text.startswith("/"):
        TICKET.pop(uid, None)
    if uid in pending and is_admin(uid) and pending[uid] in ("__vipurl", "__viptext"):
        kind = pending[uid]
        if text.startswith("/cancel"):
            pending.pop(uid, None)
            await bot.send(chat_id, "لغو شد.", kb([[("⬅️ اشتراک پولی", "a:vip")]]))
            return
        t = text.strip()
        if kind == "__vipurl":
            if t.startswith("@"):
                t = "https://t.me/" + t[1:]
            if not re.match(r"^(https?|tg)://\S+$", t):
                await bot.send(chat_id, "❌ لینک باید با https:// یا @ شروع بشه (یا /cancel).")
                return
            db.set_setting("vip_url", t)
        else:
            db.set_setting("vip_text", "" if t in ("پیش‌فرض", "پیشفرض", "default") else t[:1500])
        pending.pop(uid, None)
        await bot.send(chat_id, "✅ ذخیره شد؛ دفعه‌ی بعد که کاربرها برنامه رو باز کنن اعمال می‌شه.", kb([[("⬅️ اشتراک پولی", "a:vip")]]))
        return
    if uid in pending and is_admin(uid) and pending[uid] == "__mcipanel":
        import mcihosts
        back = kb([[("⬅️ برگشت", "a:scan:mci")]])
        if text.startswith("/cancel"):
            pending.pop(uid, None)
            await bot.send(chat_id, "لغو شد.", back)
            return
        try:  # has a password in it: don't leave it in the chat
            await bot.call("deleteMessage", chat_id=chat_id, message_id=m["message_id"])
        except TgError:
            pass
        parts = [x.strip() for x in text.strip().splitlines() if x.strip()]
        try:
            if len(parts) != 3:
                raise ValueError("lines")
            url = mcihosts.clean_url(parts[0])
        except ValueError:
            await bot.send(chat_id, "❌ باید دقیقاً سه خط باشه: آدرس پنل (با https://)، یوزرنیم، پسورد. دوباره بفرست یا /cancel")
            return
        try:
            n = await mcihosts.test_panel(url, parts[1], parts[2])
        except Exception as e:
            await bot.send(chat_id, "❌ به این پنل وصل نشد: " + esc(str(e)[:300]) + "\n\nدوباره بفرست یا /cancel")
            return
        try:
            mcihosts.add_panel(url, parts[1], parts[2])
        except ValueError:
            pending.pop(uid, None)
            await bot.send(chat_id, "❌ بیشتر از این نمی‌شه پنل اضافه کرد.", back)
            return
        pending.pop(uid, None)
        await bot.send(chat_id, "✅ پنل <code>" + esc(url) + "</code> اضافه شد.\n" +
                       ("%d هاست با آدرس 90.98 پیدا شد." % n if n else "⚠️ هنوز هاستی با آدرس 90.98.x.x نداره؛ آدرس هاست‌های فستلی رو یه بار دستی روی یه IP از 90.98 بذار."),
                       kb([[("🔄 آپدیت همین الان", "a:scan:mcirun")], [("⬅️ برگشت", "a:scan:mci")]]))
        return
    if uid in pending and is_admin(uid) and pending[uid] in ("__cftok", "__cfname"):
        import cfdns, scanner
        kind = pending[uid]
        if text.startswith("/cancel"):
            pending.pop(uid, None)
            await bot.send(chat_id, "لغو شد.", kb([[("⬅️ اسکنر", "a:scan")]]))
            return
        if kind == "__cftok":
            try:  # the token is a secret: don't leave it in the chat
                await bot.call("deleteMessage", chat_id=chat_id, message_id=m["message_id"])
            except TgError:
                pass
            old = db.get_setting("cf_token", "")
            db.set_setting("cf_token", text.strip())
            ok, res = await cfdns.check()
            if not ok:
                db.set_setting("cf_token", old)
                await bot.send(chat_id, "❌ با این توکن نشد: " + esc(str(res)[:300]) + "\n\nیه توکن دیگه بفرست یا /cancel")
                return
            pending.pop(uid, None)
            await bot.send(chat_id, "✅ توکن ذخیره شد و به دامنه دسترسی داره (" + str(len(res)) + " رکورد فعلی).", kb([[("🔍 وضعیت DNS", "a:scan:dns")], [("⬅️ اسکنر", "a:scan")]]))
            return
        d = text.strip().lower().rstrip(".")
        if not scanner.DOMAIN_RE.match(d):
            await bot.send(chat_id, "❌ این دامنه درست نیست؛ مثلاً <code>ipfast.example.com</code> (یا /cancel).")
            return
        db.set_setting("cf_dns_name", d)
        pending.pop(uid, None)
        await bot.send(chat_id, "✅ از این به بعد IPها پشت <code>" + esc(d) + "</code> قرار می‌گیرن.", kb([[("⬅️ اسکنر", "a:scan")]]))
        return
    if uid in pending and is_admin(uid) and pending[uid] in ("__scancf", "__scandom", "__scann"):
        import scanner
        kind = pending[uid]
        if text.startswith("/cancel"):
            pending.pop(uid, None)
            await bot.send(chat_id, "لغو شد.", kb([[("⬅️ اسکنر", "a:scan")]]))
            return
        try:
            {"__scancf": scanner.set_cf, "__scandom": scanner.set_domain, "__scann": scanner.set_count}[kind](text)
        except (ValueError, TypeError):
            await bot.send(chat_id, {"__scancf": "❌ این لینک کانفیگ نیست؛ یه لینک vless:// یا vmess:// یا trojan:// بفرست (یا /cancel).",
                                     "__scandom": "❌ این دامنه درست نیست؛ مثلاً <code>ipfast.com</code> (یا /cancel).",
                                     "__scann": "❌ یه عدد بین ۱ تا ۱۰ بفرست (یا /cancel)."}[kind])
            return
        pending.pop(uid, None)
        await bot.send(chat_id, "✅ ذخیره شد؛ دفعه‌ی بعد که کاربرها برنامه رو باز کنن اعمال می‌شه.", kb([[("⬅️ اسکنر", "a:scan")]]))
        return
    if uid in pending and is_admin(uid) and pending[uid] == "__bg":
        import bgs, httpc
        if text.startswith("/cancel"):
            pending.pop(uid, None)
            await bot.send(chat_id, "لغو شد.")
            return
        sizes = m.get("photo") or []
        if not sizes:
            await bot.send(chat_id, "عکس رو به شکل <b>عکس</b> بفرست (نه فایل) 🙂 یا /cancel")
            return
        cap = (m.get("caption") or "").strip()
        cat = "other"
        for k, w in (("car", ("ماشین", "car")), ("nature", ("طبیعت", "nature"))):
            for x in w:
                if cap.lower().startswith(x):
                    cat, cap = k, cap[len(x):].lstrip(" :：-")
        small = next((p for p in sizes if max(p.get("width", 0), p.get("height", 0)) >= 300), sizes[-1])
        try:
            async def dl(p):
                f = await bot.call("getFile", file_id=p["file_id"])
                code, _, data = await httpc.request("GET", f"https://api.telegram.org/file/bot{C.BOT_TOKEN}/{f['file_path']}", timeout=60)
                if code != 200:
                    raise TgError(f"download {code}")
                return data
            bgs.add(cap or "پس‌زمینه", cat, await dl(sizes[-1]), await dl(small))
            pending.pop(uid, None)
            await bot.send(chat_id, "✅ پس‌زمینه اضافه شد؛ دفعه‌ی بعد که کاربرها برنامه رو باز کنن توی لیست هست.",
                           kb([[("➕ یکی دیگه", "a:bg:new")], [("⬅️ پس‌زمینه‌ها", "a:bg")]]))
        except Exception as e:
            await bot.send(chat_id, "❌ ذخیره نشد: " + esc(e))
        return
    if uid in pending and is_admin(uid) and pending[uid] == "__pimg":
        import popimg
        photo = (m.get("photo") or [None])[-1] or (m.get("document") if (m.get("document") or {}).get("mime_type", "").startswith("image/") else None)
        if text.startswith("/cancel"):
            pending.pop(uid, None)
            await bot.send(chat_id, "لغو شد.")
            return
        if not photo:
            await bot.send(chat_id, "عکس بفرست 🙂 (یا /cancel)")
            return
        try:
            f = await bot.call("getFile", file_id=photo["file_id"])
            import httpc
            code, _, data = await httpc.request("GET", f"https://api.telegram.org/file/bot{C.BOT_TOKEN}/{f['file_path']}", timeout=60)
            if code != 200:
                raise TgError(f"download {code}")
            popimg.save(data, "png" if f["file_path"].endswith(".png") else "jpg")
            pending.pop(uid, None)
            await bot.send(chat_id, "✅ عکس شروع برنامه عوض شد. از دفعه‌ی بعد که کاربرها برنامه رو باز کنن نشون داده می‌شه.", kb([[("⬅️ برگشت", "a:pimg")]]))
        except Exception as e:
            await bot.send(chat_id, "❌ ذخیره نشد: " + esc(e))
        return
    if uid in pending and is_admin(uid) and pending[uid] == "__cl_text" and text and not text.startswith("/"):
        lines = [l for l in text.strip().split("\n")]
        title, body = lines[0].strip()[:120], "\n".join(lines[1:]).strip()[:4000]
        nid = db.news_add(title, body, [])
        pending[uid] = f"__cl_img:{nid}"
        await bot.send(chat_id, f"✅ متن ثبت شد (#{nid}).\n\n🖼 حالا اگه عکس داری بفرست (یکی‌یکی یا آلبوم). وقتی تموم شد /done بزن.")
        return
    if uid in pending and is_admin(uid) and pending[uid].startswith("__cl_img:"):
        nid = int(pending[uid].split(":")[1])
        if text.startswith(("/done", "/cancel")):
            pending.pop(uid)
            await bot.send(chat_id, "✅ تغییر توی مینی‌اپ منتشر شد.")
            await changelog_admin(chat_id)
            return
        photo = (m.get("photo") or [None])[-1] or (m.get("document") if (m.get("document") or {}).get("mime_type", "").startswith("image/") else None)
        if photo:
            try:
                name = await save_tg_photo(photo["file_id"], nid, m["message_id"])
            except Exception as e:
                await bot.send(chat_id, "❌ عکس ذخیره نشد: " + esc(e))
                return
            async with NEWS_LOCK:  # album photos arrive together
                item = next((i for i in db.news_list(200) if i["id"] == nid), None)
                if item is not None:
                    db.news_set_images(nid, item["images"] + [name])
                    n = len(item["images"]) + 1
            await bot.send(chat_id, f"🖼 عکس {fa(n)} اضافه شد. عکس بعدی یا /done")
        return
    if uid in pending and is_admin(uid) and pending[uid] == "__news":
        if text.startswith("/done"):
            pending.pop(uid)
            msgs = _news_draft.pop(uid, [])
            if msgs:
                db.set_setting("news_msgs", json.dumps(msgs))
                await bot.send(chat_id, f"✅ خبر با {fa(len(msgs))} پیام ذخیره شد.")
            else:
                await bot.send(chat_id, "هیچ پیامی نفرستادی؛ خبر قبلی دست نخورد.")
            await news_admin(chat_id)
            return
        if not text.startswith("/cancel"):
            _news_draft.setdefault(uid, []).append([chat_id, m["message_id"]])
            return
        _news_draft.pop(uid, None)
    if text.startswith("/cancel"):
        pending.pop(uid, None)
        await send_home(chat_id, uid)
        return
    if is_admin(uid) and m.get("reply_to_message") and not text.startswith("/"):
        device = db.support_map_get(chat_id, m["reply_to_message"]["message_id"])
        if device and device.startswith("tk:"):
            await ticket_reply(m, chat_id, int(device[3:]))
            return
        if device and text:
            db.support_add(device, "admin", text[:3000])
            await bot.send(chat_id, "✅ جوابت توی اپ کاربر نشون داده می‌شه.", reply_to_message_id=m["message_id"])
            return
    if is_admin(uid) and uid not in pending:
        found = proxies.from_message(m)
        if found:  # an admin forwarded a channel post (or pasted proxies): extract, test, save
            fwd = (m.get("forward_origin") or {}).get("chat", {}).get("username") or "forward"
            n, ok, new = await proxies.save_tested(found, fwd)
            await bot.send(chat_id, f"🛰 {fa(n)} پروکسی پیدا شد — {fa(ok)} تا سالم، {fa(new)} تا جدید. برای اپ فرستاده شد ✅")
            return
    if uid in pending and is_admin(uid) and pending[uid].startswith("__bc_") and not text.startswith("/"):
        mode = pending.pop(uid)[5:]
        _bc_draft[uid] = (mode, chat_id, m["message_id"])
        n = len(db.all_user_ids())
        await bot.call("copyMessage" if mode == "copy" else "forwardMessage", chat_id=chat_id, from_chat_id=chat_id, message_id=m["message_id"])
        await bot.send(chat_id, f"👆 پیش‌نمایش. این پیام برای <b>{fa(n)}</b> کاربر " + ("فرستاده" if mode == "copy" else "فوروارد") + " بشه؟",
                       kb([[("✅ ارسال", "a:bc:go"), ("❌ لغو", "a:bc:cancel")]]))
        return
    if uid in pending and is_admin(uid) and pending[uid] == "__sticker" and (m.get("sticker") or "addstickers/" in text):
        pending.pop(uid)
        name = (m.get("sticker") or {}).get("set_name") or text.split("addstickers/")[-1].split("?")[0].strip("/ ")
        if not name:
            await bot.send(chat_id, "❌ این استیکر توی هیچ پکی نیست؛ یه استیکر از یه پک بفرست.")
            return
        try:
            title, n = await load_sticker_set(name)
            db.set_setting("sticker_on", "1")
            await bot.send(chat_id, f"✅ پک «{esc(title)}» با {n} استیکر انتخاب و روشن شد.")
        except TgError as e:
            await bot.send(chat_id, "❌ پک پیدا نشد: " + esc(e))
        await sticker_admin(chat_id)
        return
    if uid in pending and is_admin(uid) and pending[uid] == "__jc_add" and text and not text.startswith("/"):
        pending.pop(uid)
        ch = parse_channel(text)
        if not ch:
            await bot.send(chat_id, "❌ آیدی کانال درست نبود. مثلاً <code>@NUFiLTER</code> بفرست.")
            return
        try:
            info = await bot.call("getChat", chat_id=ch["id"])
            ch["title"] = info.get("title") or ch["title"]
            if not ch.get("url"):
                ch["url"] = info.get("invite_link") or ("https://t.me/" + info["username"] if info.get("username") else "")
        except TgError as e:
            await bot.send(chat_id, "⚠️ ربات به این کانال دسترسی نداره (" + esc(e) + "). اول ربات رو توی کانال ادمین کن؛ کانال اضافه شد ولی تا اون موقع چک نمی‌شه.")
        chs = [c for c in join_channels() if c["id"] != ch["id"]] + [ch]
        set_join_channels(chs)
        await join_admin(chat_id)
        return
    if uid in pending and is_admin(uid) and pending[uid] == "__notify" and text and not text.startswith("/"):
        pending.pop(uid)
        lines = [l.strip() for l in text.strip().split("\n")]
        url = next((l for l in lines if l.startswith(("https://", "http://", "tg://")) and " " not in l), "")
        lines = [l for l in lines if l != url]
        title, body = (lines[0] if lines else ""), "\n".join(lines[1:]).strip()
        nid = db.notice_add(title[:80], body[:900], url)
        await bot.send(chat_id, f"✅ اعلان #{nid} ثبت شد.\n\n<b>{esc(title)}</b>\n{esc(body)}" + (f"\n🔗 {esc(url)}" if url else "") +
                       "\n\nگوشی‌ها معمولاً تا ۱۵ دقیقه دریافتش می‌کنن (هر کس اپ رو باز کنه، همون لحظه).")
        return
    if uid in pending and is_admin(uid) and pending[uid] == "__px_add" and text and not text.startswith("/"):
        pending.pop(uid)
        add = [proxies.norm_channel(x) for x in text.replace(",", "\n").split()]
        add = [a for a in add if a]
        proxies.set_channels(proxies.channels() + add)
        await bot.send(chat_id, f"✅ {fa(len(add))} کانال اضافه شد. در حال استخراج…" if add else "❌ آیدی کانال درست نبود.")
        if add:
            found, new, errors, report = await proxies.collect()
            await bot.send(chat_id, f"✅ {fa(found)} پروکسی پیدا شد، {fa(new)} تا جدید.\n\n" + esc("\n".join(report[:30])),
                           kb([[("🛰 مدیریت پروکسی‌ها", "a:px")]]))
        return
    if uid in pending and is_admin(uid) and text and not text.startswith("/"):
        await admin_text_input(chat_id, uid, text)
        return
    if text.startswith("/start"):
        arg = text.split(maxsplit=1)[1] if " " in text else ""
        if arg.startswith("w_"):  # confirmation from the iPhone/computer web app
            await web_confirm(chat_id, uid, arg[2:])
            return
        if arg.startswith("i_"):  # login from the iPhone home-screen app
            await iphone_confirm(chat_id, uid, arg[2:])
            return
        if arg == "news":
            await send_news(chat_id)
            return
        if arg == "safe":
            await send_safe(chat_id)
            return
        if arg in ("help", "guide", "faq") or arg.startswith(("faq_", "help_")):
            kind = "f" if arg.startswith("faq") else "g"
            item = arg.split("_", 1)[1] if "_" in arg else ""
            await (help_item(chat_id, kind, item) if item else help_menu(chat_id, kind))
            return
        if arg in ("ticket", "support"):
            await ticket_start(chat_id, uid)
            return
        if arg == "ios":
            await send_ios(chat_id, uid)
        elif arg == "apk":
            await send_apk(chat_id)
        else:
            await send_home(chat_id, uid)
    elif text.startswith("/admin") and is_admin(uid):
        await check_join_rights()
        await bot.send(chat_id, admin_text(), admin_kb())
    else:
        await send_home(chat_id, uid)


# ---------------- broadcast (copy or forward one message to every bot user) ----------------
BROADCAST = {"running": False, "stop": False}
_bc_draft = {}  # admin id -> (mode, chat_id, message_id)


async def broadcast_task(admin_chat, mode, from_chat, msg_id):
    ids = db.all_user_ids()
    BROADCAST.update(running=True, stop=False)
    ok = blocked = failed = 0
    prog = await bot.call("sendMessage", chat_id=admin_chat, text=f"📣 ارسال به {fa(len(ids))} نفر شروع شد…")
    t0 = time.time()
    for i, uid in enumerate(ids, 1):
        if BROADCAST["stop"]:
            break
        for attempt in range(3):
            try:
                if mode == "fwd":
                    await bot.call("forwardMessage", chat_id=uid, from_chat_id=from_chat, message_id=msg_id)
                else:
                    await bot.call("copyMessage", chat_id=uid, from_chat_id=from_chat, message_id=msg_id)
                ok += 1
                break
            except TgError as e:
                s = str(e)
                m = re.search(r"retry after (\d+)", s)
                if m and attempt < 2:
                    await asyncio.sleep(int(m.group(1)) + 1)
                    continue
                if "blocked" in s or "deactivated" in s or "chat not found" in s:
                    blocked += 1
                else:
                    failed += 1
                break
        await asyncio.sleep(0.045)  # ~20 messages a second, under Telegram's limit
        if i % 200 == 0:
            try:
                await bot.call("editMessageText", chat_id=admin_chat, message_id=prog["message_id"],
                               text=f"📣 در حال ارسال… {fa(i)}/{fa(len(ids))}\n✅ {fa(ok)} | 🚫 {fa(blocked)} | ⚠️ {fa(failed)}",
                               reply_markup={"inline_keyboard": [[{"text": "⛔️ توقف ارسال", "callback_data": "a:bc:stop"}]]})
            except TgError:
                pass
    BROADCAST["running"] = False
    await bot.call("sendMessage", chat_id=admin_chat, parse_mode="HTML",
                   text=("⛔️ ارسال متوقف شد." if BROADCAST["stop"] else "✅ <b>ارسال همگانی تموم شد</b>") +
                   f"\n\nموفق: {fa(ok)}\nربات رو بلاک کردن: {fa(blocked)}\nخطا: {fa(failed)}\nزمان: {fa(int(time.time() - t0))} ثانیه")


# ---------------- news page (t.me/<bot>?start=news): messages the admin saved, copied to the user ----------------
_news_draft = {}


def news_msgs():
    try:
        return json.loads(db.get_setting("news_msgs", "[]") or "[]")
    except ValueError:
        return []


def jalali(ts):
    """Unix time -> '۸ آذر ۱۴۰۵' (Tehran)."""
    import datetime
    d = datetime.datetime.utcfromtimestamp(ts + 12600).date()
    gy, gm, gd = d.year, d.month, d.day
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = 355666 + (365 * gy) + ((gy2 + 3) // 4) - ((gy2 + 99) // 100) + ((gy2 + 399) // 400) + gd + g_d_m[gm - 1]
    jy = -1595 + (33 * (days // 12053)); days %= 12053
    jy += 4 * (days // 1461); days %= 1461
    if days > 365:
        jy += (days - 1) // 365; days = (days - 1) % 365
    jm = 1 + days // 31 if days < 186 else 7 + (days - 186) // 30
    jd = 1 + (days % 31 if days < 186 else (days - 186) % 30)
    months = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور", "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]
    return f"{fa(jd)} {months[jm - 1]} {fa(jy)}"


async def _news_photos(chat_id, images):
    """Sends a news item's pictures (album); file_ids are cached so each picture is uploaded only once."""
    import newsapp
    media, files = [], {}
    for n, name in enumerate(images[:10]):
        fid = db.get_setting("nfid:" + name, "")
        if fid:
            media.append({"type": "photo", "media": fid})
            continue
        p = newsapp.image_path(name)
        if not p:
            continue
        with open(p, "rb") as f:
            files[f"p{n}"] = (name, f.read(), "image/png" if name.endswith(".png") else "image/jpeg")
        media.append({"type": "photo", "media": f"attach://p{n}"})
    if not media:
        return
    if len(media) == 1:
        m = media[0]["media"]
        res = await bot.call("sendPhoto", http_timeout=120, chat_id=chat_id, photo=None if m.startswith("attach://") else m,
                             files={"photo": files[m[9:]]} if m.startswith("attach://") else None)
        res = [res]
    else:
        res = await bot.call("sendMediaGroup", http_timeout=180, chat_id=chat_id, media=media, files=files or None)
    names = [x for x in images[:10] if db.get_setting("nfid:" + x, "") or newsapp.image_path(x)]
    for name, msg in zip(names, res or []):
        try:
            if not db.get_setting("nfid:" + name, ""):
                db.set_setting("nfid:" + name, msg["photo"][-1]["file_id"])
        except (KeyError, IndexError, TypeError):
            pass


async def show_news(chat_id, idx=0):
    """The app's changelog right inside Telegram: newest first, with its pictures and older/newer buttons."""
    items = db.news_list(50)
    if not items:
        await bot.send(chat_id, "📰 فعلاً خبر تازه‌ای نیست.")
        return
    idx = max(0, min(idx, len(items) - 1))
    it = items[idx]
    await maybe_sticker(chat_id)
    try:
        await _news_photos(chat_id, it["images"])
    except Exception as e:
        log.info("news photos: %s", e)
    head = "🆕 <b>تازه‌ترین تغییرات</b>\n\n" if idx == 0 else ""
    text = (f"{head}<b>{esc(it['title'])}</b>\n📅 {jalali(it['created_at'])}\n\n{esc(it['body'] or '')}"
            f"\n\n— خبر {fa(idx + 1)} از {fa(len(items))}")[:4000]
    nav = []
    if idx + 1 < len(items):
        nav.append(("⬅️ خبر قبلی", f"nw:{idx + 1}"))
    if idx > 0:
        nav.append(("خبر بعدی ➡️", f"nw:{idx - 1}"))
    rows = ([nav] if nav else []) + [[("🤖 دانلود آخرین نسخه", "apk")]]
    if C.public_base():
        rows.append([("📰 همه‌ی تغییرات (مینی‌اپ)", ("webapp", C.public_base() + "/news"))])
    rows.append([("🏠 منو", "home")])
    await bot.send(chat_id, text, kb(rows))


async def send_news(chat_id):
    await show_news(chat_id, 0)
    return
    if C.public_base():
        url = C.public_base() + "/news"
        await bot.send(chat_id, "🆕 <b>تازه‌های NF VPN</b>\n\nهمه‌ی تغییرات و امکانات جدید برنامه رو اینجا ببین 👇",
                       kb([[("📰 باز کردن تغییرات", ("webapp", url))], [("🌐 باز کردن در مرورگر", url)]]))
        return
    msgs = news_msgs()
    if not msgs:
        await bot.send(chat_id, "📰 فعلاً خبر تازه‌ای نیست.")
        return
    await maybe_sticker(chat_id)
    for from_chat, mid in msgs:
        try:
            await bot.call("copyMessage", chat_id=chat_id, from_chat_id=from_chat, message_id=mid)
        except TgError as e:
            log.warning("news copy: %s", e)
        await asyncio.sleep(0.05)


async def group_admin(chat_id):
    days = db.counter_days("grp_answers", 7)
    t = ["👥 <b>ربات گروه کامنت‌ها</b>", "",
         "ربات سؤال‌های نصب و «وصل نمی‌شه» رو (مخصوصاً آیفونی‌ها) توی گروه تشخیص می‌ده و با آموزش و دکمه جواب می‌ده.",
         "", f"وضعیت: {'🟢 روشن' if groupbot.enabled() else '🔴 خاموش'}",
         f"جواب‌های امروز: {fa(days.get(db.tehran_day(), 0))} — ۷ روز اخیر: {fa(sum(days.values()))}", "",
         "<b>راه‌اندازی:</b>",
         "۱. ربات رو به گروه کامنت‌های کانال اضافه کن و <b>ادمینش کن</b> (تا همه‌ی پیام‌ها رو ببینه).",
         "۲. یا توی BotFather: /setprivacy ← ربات ← Disable",
         "", "متن هر جواب رو با دکمه‌های پایین عوض کن (برای برگشت به پیش‌فرض «-» بفرست)."]
    rows = [[("🔴 خاموش کن" if groupbot.enabled() else "🟢 روشن کن", "a:grp:tog")]]
    keys = list(groupbot.TITLES)
    rows += [[(groupbot.TITLES[a], f"a:set:{a}"), (groupbot.TITLES[b], f"a:set:{b}")] for a, b in zip(keys[::2], keys[1::2])]
    if len(keys) % 2:
        rows.append([(groupbot.TITLES[keys[-1]], f"a:set:{keys[-1]}")])
    rows += [[("⬅️ برگشت", "adm")]]
    await bot.send(chat_id, "\n".join(t), kb(rows))


async def group_reply(chat_id, key, reply_to=None, edit_id=None):
    import webfree
    me = webfree.BOT_USERNAME
    if not me:
        try:
            me = webfree.BOT_USERNAME = (await bot.call("getMe")).get("username", "")
        except TgError:
            me = ""
    text = groupbot.text_for(key)
    markup = groupbot.buttons(key, me, C.public_base())
    for t in (text, esc(text)):  # admin text with broken HTML -> send it plain
        try:
            if edit_id:
                return await bot.call("editMessageText", chat_id=chat_id, message_id=edit_id, text=t, parse_mode="HTML",
                                      reply_markup=markup, link_preview_options={"is_disabled": True})
            extra = {"reply_parameters": {"message_id": reply_to, "allow_sending_without_reply": True}} if reply_to else {}
            return await bot.send(chat_id, t, markup, **extra)
        except TgError as e:
            if "parse" not in str(e).lower() and "entit" not in str(e).lower():
                log.info("group reply: %s", e)
                return None


async def on_group_message(m):
    if not groupbot.enabled() or m.get("sender_chat") or m.get("is_automatic_forward"):
        return
    frm = m.get("from") or {}
    uid = frm.get("id", 0)
    if not uid or frm.get("is_bot") or is_admin(uid):
        return
    text = m.get("text") or m.get("caption") or ""
    r = m.get("reply_to_message") or {}
    rf = r.get("from") or {}
    if r and not r.get("is_automatic_forward") and not r.get("sender_chat") and not rf.get("is_bot") and rf.get("id") not in (uid, None):
        return  # people talking to each other
    import webfree
    directed = bool(rf.get("is_bot")) or (bool(webfree.BOT_USERNAME) and ("@" + webfree.BOT_USERNAME.lower()) in text.lower())
    key = groupbot.classify(text, uid, directed)
    if not key or not groupbot.should_answer(m["chat"]["id"], uid, key):
        return
    if key == "ask":
        await bot.send(m["chat"]["id"], groupbot.ASK, groupbot.ask_kb(uid),
                       reply_parameters={"message_id": m["message_id"], "allow_sending_without_reply": True})
    else:
        await group_reply(m["chat"]["id"], key, reply_to=m["message_id"])


async def on_group_callback(c, msg, data):
    parts = data.split(":")
    if len(parts) != 3 or parts[1] not in ("ios", "and", "pc"):
        await bot.answer(c["id"])
        return
    if parts[2] != str(c["from"]["id"]):
        await bot.answer(c["id"], "این سؤال برای یه نفر دیگه‌ست 🙂 اگه مشکل داری خودت پیام بده.", alert=True)
        return
    await bot.answer(c["id"])
    groupbot._plat[c["from"]["id"]] = (parts[1], time.time())
    key = "grp_pc" if parts[1] == "pc" else f"grp_{parts[1]}_fail"
    await group_reply(msg["chat"]["id"], key, edit_id=msg.get("message_id"))


async def changelog_admin(chat_id):
    import webfree
    me = webfree.BOT_USERNAME or "YourBot"
    items = db.news_list(10)
    t = ["📰 <b>تغییرات (مینی‌اپ)</b>", "",
         f"لینک برای کاربرها (همیشه آخرین تغییرات): <code>https://t.me/{esc(me)}?start=news</code>",
         f"صفحه‌ی مستقیم: {esc(C.public_base() + '/news')}", ""]
    t += [f"#{i['id']} — {esc(i['title'])} ({fa(len(i['images']))} عکس)" for i in items] or ["هنوز تغییری ثبت نشده."]
    rows = [[("➕ تغییر جدید", "a:cl:new")]] + [[(f"❌ حذف #{i['id']}", f"a:cl:del:{i['id']}")] for i in items[:8]] + [[("⬅️ برگشت", "adm")]]
    await bot.send(chat_id, "\n".join(t), kb(rows))


async def save_tg_photo(file_id, nid, n):
    import httpc
    import newsapp
    f = await bot.call("getFile", file_id=file_id)
    code, _, data = await httpc.request("GET", f"https://api.telegram.org/file/bot{C.BOT_TOKEN}/{f['file_path']}", timeout=60)
    if code != 200:
        raise TgError(f"download {code}")
    return newsapp.save_image(data, nid, n, "png" if f["file_path"].endswith(".png") else "jpg")


async def news_admin(chat_id):
    import webfree
    me = webfree.BOT_USERNAME or "YourBot"
    await bot.send(chat_id, "📰 <b>خبرها / تغییرات (news)</b>\n\n"
                            f"پیام‌های ذخیره‌شده: {fa(len(news_msgs()))}\n"
                            f"لینک ثابت (همیشه آخرین خبر رو نشون می‌ده):\n<code>https://t.me/{esc(me)}?start=news</code>\n\n"
                            "با «✏️ خبر جدید» هر چند تا پیام (متن، عکس، آلبوم، ویدیو…) بفرست و آخرش /done بزن. "
                            "پیام‌ها رو از این چت پاک نکن، چون از همین‌جا برای کاربرها کپی می‌شن.",
                   kb([[("✏️ خبر جدید", "a:nw:new"), ("👁 پیش‌نمایش", "a:nw:view")], [("🗑 پاک کردن خبر", "a:nw:del")], [("⬅️ برگشت", "adm")]]))


# ---------------- random sticker before every message to a user ----------------
_last_sticker = {}


def sticker_ids():
    try:
        return json.loads(db.get_setting("sticker_ids", "[]") or "[]")
    except ValueError:
        return []


async def load_sticker_set(name):
    st = await bot.call("getStickerSet", name=name)
    ids = [s["file_id"] for s in st.get("stickers", []) if s.get("file_id")]
    db.set_setting("sticker_set", name)
    db.set_setting("sticker_title", st.get("title") or name)
    db.set_setting("sticker_ids", json.dumps(ids))
    return st.get("title") or name, len(ids)


async def maybe_sticker(chat_id):
    """One random sticker from the chosen pack before the bot's reply (users only, at most one per few seconds)."""
    try:
        if db.get_setting("sticker_on", "0") != "1" or not isinstance(chat_id, int) or chat_id <= 0 or is_admin(chat_id):
            return
        now = time.time()
        if now - _last_sticker.get(chat_id, 0) < 6:
            return
        ids = sticker_ids()
        if not ids:
            return
        _last_sticker[chat_id] = now
        await bot.call("sendSticker", chat_id=chat_id, sticker=secrets.choice(ids))
    except Exception as e:
        log.debug("sticker: %s", e)


_orig_send, _orig_doc = Bot.send, Bot.send_document


async def _send_with_sticker(self, chat_id, text, kb=None, **kw):
    await maybe_sticker(chat_id)
    return await _orig_send(self, chat_id, text, kb, **kw)


async def _doc_with_sticker(self, chat_id, *a, **kw):
    await maybe_sticker(chat_id)
    return await _orig_doc(self, chat_id, *a, **kw)


Bot.send, Bot.send_document = _send_with_sticker, _doc_with_sticker


async def sticker_admin(chat_id):
    on = db.get_setting("sticker_on", "0") == "1"
    name = db.get_setting("sticker_set", "")
    t = ["🎭 <b>استیکر قبل از پیام‌ها</b>", "",
         f"وضعیت: {'🟢 روشن' if on else '🔴 خاموش'}",
         f"پک: {esc(db.get_setting('sticker_title', '') or '—')} ({len(sticker_ids())} استیکر)" + (f" — t.me/addstickers/{esc(name)}" if name else ""),
         "", "هر بار ربات به کاربر پیام بده، اول یه استیکر تصادفی از این پک می‌فرسته و بعد جواب رو."]
    await bot.send(chat_id, "\n".join(t), kb([[("🔴 خاموش کردن" if on else "🟢 روشن کردن", "a:stk:tog")],
                                              [("🎭 انتخاب پک استیکر", "a:stk:set")], [("⬅️ برگشت", "adm")]]))


# ---------------- forced channel join (several channels) ----------------
JOIN_RIGHTS = {}  # channel id -> (ok, reason)


def join_channels():
    raw = db.get_setting("join_channels")
    if raw is None:  # first run: the channel from .env
        return [{"id": C.CHANNEL_ID, "url": C.CHANNEL_URL, "title": C.CHANNEL_ID}] if C.CHANNEL_ID else []
    try:
        return json.loads(raw) or []
    except ValueError:
        return []


def set_join_channels(lst):
    db.set_setting("join_channels", json.dumps(lst, ensure_ascii=False))


def force_join():
    return db.get_setting("free_force_join", "1") == "1" and bool(join_channels())


async def check_join_rights():
    """Is the bot an admin in every forced channel? (Telegram only lets admins check members.)"""
    try:
        me = (await bot.call("getMe")).get("id")
    except TgError:
        return
    if not me:
        return
    for ch in join_channels():
        try:
            m = await bot.call("getChatMember", chat_id=ch["id"], user_id=me)
            ok = m.get("status") in ("administrator", "creator")
            JOIN_RIGHTS[ch["id"]] = (ok, "" if ok else "ربات ادمین نیست")
        except TgError as e:
            JOIN_RIGHTS[ch["id"]] = (False, str(e))


def join_summary():
    chs = join_channels()
    if not force_join():
        return "📢 عضویت اجباری: خاموش" + (f" ({len(chs)} کانال)" if chs else " — کانالی اضافه نشده")
    bad = [c for c in chs if not JOIN_RIGHTS.get(c["id"], (None,))[0]]
    return f"📢 عضویت اجباری: روشن، {len(chs)} کانال" + (f" — ⚠️ ربات توی {len(bad)} کانال ادمین نیست" if bad else " ✅")


async def _channel_link(ch):
    """A working join link: a private channel added by its numeric id without a link gets one made by the bot."""
    u = ch.get("url") or ""
    if u.startswith("http") and not re.match(r"^https?://t\.me/-?\d+/?$", u):
        return u
    if not str(ch["id"]).startswith("-100"):
        return "https://t.me/" + str(ch["id"]).lstrip("@")
    try:
        r = await bot.call("createChatInviteLink", chat_id=ch["id"], name="NF VPN")
        u = r.get("invite_link") or ""
    except TgError as e:
        log.warning("invite link for %s: %s", ch["id"], e)
        return ""
    if u:  # remember it so the button keeps working
        chs = join_channels()
        for c in chs:
            if c["id"] == ch["id"]:
                c["url"] = u
        set_join_channels(chs)
        ch["url"] = u
    return u


async def _member_status(ch, uid):
    """'member' / 'left' / … for the user in this channel, or None if the bot can't check (not admin there)."""
    try:
        m = await bot.call("getChatMember", chat_id=ch["id"], user_id=uid)
    except TgError as e:
        log.warning("getChatMember %s: %s", ch["id"], e)
        JOIN_RIGHTS[ch["id"]] = (False, str(e))
        return None
    st = m.get("status") or ""
    return "member" if st in ("creator", "administrator", "member") or (st == "restricted" and m.get("is_member")) else st


async def missing_channels(uid, retry=False):
    """Forced channels the user hasn't joined. A channel the bot can't check (not admin) is skipped.
    retry: the user just said "I've joined" — Telegram can take a moment to report a new member, so look again."""
    out = []
    for ch in join_channels():
        st = await _member_status(ch, uid)
        if st not in (None, "member") and retry:
            await asyncio.sleep(2.5)
            st = await _member_status(ch, uid)
        if st in (None, "member"):
            continue
        log.info("join check: user %s is '%s' in %s", uid, st, ch["id"])
        ch = dict(ch)
        ch["url"] = await _channel_link(ch)
        out.append(ch)
    return out


async def is_member(uid):
    return not await missing_channels(uid)


def join_kb(missing, done_cb):
    rows = [[("✈️ عضویت در " + (c.get("title") or c["id"]), c["url"])] for c in missing if (c.get("url") or "").startswith("http")]
    return kb(rows + [[("✅ عضو شدم", done_cb)]])


async def join_gate(chat_id, uid, text=""):
    """Forced channel join for the bot. Returns True if the user may continue."""
    if is_admin(uid) or not force_join() or text.startswith(("/start w_", "/start i_")):
        return True
    miss = await missing_channels(uid)
    if not miss:
        return True
    await _orig_send(bot, chat_id, "📢 <b>برای استفاده از ربات، اول عضو " + ("کانال‌های" if len(miss) > 1 else "کانال") + " ما شو</b>\n\n"
                            "۱. روی دکمه‌" + ("ها" if len(miss) > 1 else "") + "ی عضویت بزن و Join کن.\n۲. برگرد و «✅ عضو شدم» رو بزن.",
                   join_kb(miss, "jchk"))
    return False


def parse_channel(text):
    """'@name' | 't.me/name' | '-100123 https://t.me/+invite' -> dict or None."""
    parts = text.strip().split()
    if not parts:
        return None
    first = parts[0]
    url = next((p for p in parts[1:] if p.startswith(("https://", "http://", "t.me/"))), "")
    if re.fullmatch(r"-100\d{6,}", first):
        return {"id": first, "url": url if url.startswith("http") else ("https://" + url if url else ""), "title": first}
    name = first
    for p in ("https://t.me/", "http://t.me/", "t.me/", "@"):
        if name.lower().startswith(p):
            name = name[len(p):]
    name = name.split("/")[0].split("?")[0]
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", name):
        return None
    return {"id": "@" + name, "url": "https://t.me/" + name, "title": "@" + name}


async def join_admin(chat_id):
    await check_join_rights()
    chs = join_channels()
    t = ["📢 <b>عضویت اجباری</b>", "",
         f"وضعیت: {'🟢 روشن' if db.get_setting('free_force_join', '1') == '1' else '🔴 خاموش'}",
         "کاربر برای استفاده از ربات و گرفتن کانفیگ وب‌اپ باید عضو همه‌ی این کانال‌ها باشه.",
         "⚠️ ربات باید توی هر کانال <b>ادمین</b> باشه (هیچ دسترسی خاصی لازم نیست)، وگرنه تلگرام نمی‌ذاره عضویت رو چک کنه.", ""]
    for c in chs:
        ok, why = JOIN_RIGHTS.get(c["id"], (None, ""))
        t.append(f"{'✅' if ok else '⚠️'} {esc(c.get('title') or c['id'])}" + ("" if ok else f" — {esc(why or 'بررسی نشده')}"))
    if not chs:
        t.append("هنوز کانالی اضافه نشده.")
    rows = [[("🔴 خاموش کردن" if db.get_setting("free_force_join", "1") == "1" else "🟢 روشن کردن", "a:fj")],
            [("➕ افزودن کانال", "a:jc:add"), ("🔄 بررسی دوباره", "a:jc")]]
    rows += [[("❌ حذف " + (c.get("title") or c["id"]), "a:jc:del:" + str(i))] for i, c in enumerate(chs)]
    rows.append([("⬅️ برگشت", "adm")])
    await bot.send(chat_id, "\n".join(t), kb(rows))


async def web_confirm(chat_id, uid, code, msg_id=None):
    import webfree
    back = [("🌐 برگشت به صفحه‌ی کانفیگ", C.public_base() + "/")] if C.public_base() else []
    miss = await missing_channels(uid, retry=bool(msg_id)) if force_join() else []
    if miss:
        text = ("📢 <b>برای گرفتن کانفیگ رایگان، اول عضو " + ("کانال‌های" if len(miss) > 1 else "کانال") + " ما شو</b>\n\n"
                "۱. روی دکمه‌ی عضویت بزن و Join کن.\n۲. برگرد و «✅ عضو شدم» رو بزن.")
        k = join_kb(miss, "wj:" + code)
        if msg_id:
            await bot.edit(chat_id, msg_id, text + "\n\n❌ هنوز عضو نشدی!", k)
        else:
            await bot.send(chat_id, text, k)
        return
    ok, msg = webfree.verify(code, uid)
    if msg_id:
        await bot.edit(chat_id, msg_id, msg, kb([back]) if back else None)
    else:
        await bot.send(chat_id, msg, kb([back]) if back else None)


async def iphone_confirm(chat_id, uid, code, msg_id=None):
    import iphoneapp
    miss = await missing_channels(uid, retry=bool(msg_id)) if force_join() else []
    if miss:
        text = ("📢 <b>برای ورود به NF VPN آیفون، اول عضو " + ("کانال‌های" if len(miss) > 1 else "کانال") + " ما شو</b>\n\n"
                "۱. روی دکمه‌ی عضویت بزن و Join کن.\n۲. برگرد و «✅ عضو شدم» رو بزن.")
        k = join_kb(miss, "ij:" + code)
        if msg_id:
            await bot.edit(chat_id, msg_id, text + "\n\n❌ هنوز عضو نشدی!", k)
        else:
            await bot.send(chat_id, text, k)
        return
    db.touch_user(uid)
    if iphoneapp.confirm(code, uid):
        msg = ("✅ <b>وارد شدی!</b>\n\nبرگرد به برنامه‌ی <b>NF VPN</b> روی آیفونت؛ چند ثانیه‌ی دیگه خودش باز می‌شه 🍏\n\n"
               "💡 اگه هنوز NF VPN رو روی صفحه‌ی گوشیت نذاشتی: توی Safari دکمه‌ی Share و بعد «Add to Home Screen» رو بزن.")
    else:
        msg = "⌛️ این لینک ورود منقضی شده. توی NF VPN دوباره «ورود با تلگرام» رو بزن."
    if msg_id:
        await bot.edit(chat_id, msg_id, msg)
    else:
        await bot.send(chat_id, msg)


async def on_callback(c):
    uid = c["from"]["id"]
    msg = c.get("message") or {}
    chat_id = msg.get("chat", {}).get("id", uid)
    data = c.get("data") or ""
    db.touch_user(uid)
    db.seen("bot", uid)
    if data == "jchk":
        if not await missing_channels(uid, retry=True):
            await bot.answer(c["id"], "✅ عضویتت تأیید شد")
            await send_home(chat_id, uid)
        else:
            await bot.answer(c["id"], "❌ هنوز عضو کانال نشدی", alert=True)
        return
    if data.startswith("g:"):
        await on_group_callback(c, msg, data)
        return
    await bot.answer(c["id"])
    if not data.startswith(("wj:", "ij:")) and not await join_gate(chat_id, uid):
        return
    if data.startswith("wj:"):
        await web_confirm(chat_id, uid, data[3:], msg.get("message_id"))
    elif data.startswith("ij:"):
        await iphone_confirm(chat_id, uid, data[3:], msg.get("message_id"))
    elif data == "home":
        TICKET.pop(uid, None)
        await send_home(chat_id, uid)
    elif data == "apk":
        await send_apk(chat_id)
    elif data == "ios":
        await send_ios(chat_id, uid)
    elif data == "links":
        await send_links(chat_id, uid)
    elif data == "tk":
        await ticket_start(chat_id, uid)
    elif data.startswith("nw:"):
        try:
            await show_news(chat_id, int(data[3:]))
        except ValueError:
            pass
    elif data in ("h:g", "h:f"):
        await help_menu(chat_id, data[2], msg.get("message_id"))
    elif data.startswith(("h:g:", "h:f:")):
        await help_item(chat_id, data[2], data[4:], msg.get("message_id"))
    elif data == "ben":
        await send_benefits(chat_id)
    elif is_admin(uid) and data == "adm":
        await check_join_rights()
        if msg.get("text", "").startswith("⚙️"):
            await bot.edit(chat_id, msg["message_id"], admin_text(), admin_kb())
        else:
            await bot.send(chat_id, admin_text(), admin_kb())
    elif is_admin(uid) and data.startswith("a:"):
        await admin_cb(chat_id, uid, msg.get("message_id"), data[2:])


async def handle_update(u):
    try:
        if "message" in u:
            await on_message(u["message"])
        elif "callback_query" in u:
            await on_callback(u["callback_query"])
    except Exception:
        log.exception("update")


async def polling():
    offset = int(db.get_setting("tg_offset", "0") or 0)
    while True:
        try:
            ups = await bot.call("getUpdates", http_timeout=70, timeout=50, offset=offset, allowed_updates=["message", "callback_query"])
            ups = ups if isinstance(ups, list) else []
            for u in ups:
                offset = u["update_id"] + 1
                asyncio.create_task(handle_update(u))
            if ups:
                db.set_setting("tg_offset", offset)
        except TgError as e:
            log.warning("polling: %s", e)
            await asyncio.sleep(3)
        except Exception:
            log.exception("polling")
            await asyncio.sleep(3)


def _mci_text(st, res, all_panels=False):
    """res: [(panel name, status, changes or error), …] from mcihosts.update(). all_panels=False: only changes and errors."""
    if st != "done":
        return {"noip": "⚠️ هنوز IP 90.98 از اسکن‌های همراه اول نیومده.", "nopanel": "⚠️ هیچ پنلی تنظیم نشده.",
                "off": "⏸ خاموشه.", "wait": "⏳ کمتر از ۲ دقیقه پیش آپدیت شده."}.get(st, st)
    out = []
    for name, s2, ch in res:
        head = "🖥 <b>" + esc(name) + "</b>: "
        if s2 == "updated":
            out.append(head + "✅ عوض شد\n" + "\n".join("   %s: <code>%s</code> ← <code>%s</code>" % (esc(r), n, o) for r, o, n in ch))
        elif s2 == "error":
            out.append(head + "❌ " + esc(ch))
        elif all_panels:
            out.append(head + ("✔️ به‌روزه" if s2 == "same" else "⚠️ هاستی با آدرس 90.98.x.x نیست"))
    return "\n".join(out)


async def _mci_update():
    """Runs in the background after an MCI Fastly scan, so the app's request isn't kept waiting on the panels."""
    import mcihosts
    try:
        st, res = await mcihosts.update()
    except Exception as e:
        log.warning("mci hosts: %s", e)
        return
    if st != "done":
        return
    changed = any(x[1] == "updated" for x in res)
    failed = any(x[1] == "error" for x in res)
    if not failed and (not changed or db.get_setting("scan_notify", "1") == "0"):
        return
    t = "📶 <b>کانفیگ‌های فستلی همراه اول</b>\n" + _mci_text(st, res)
    for a in C.ADMIN_IDS:
        try:
            await bot.send(a, t, kb([[("📶 وضعیت", "a:scan:mci")]]))
        except TgError:
            pass


def _dns_text(st, added, removed):
    import cfdns
    if st == "synced":
        return ("🌐 <code>" + esc(cfdns.name()) + "</code> به‌روز شد" +
                ("\n➕ " + " ".join("<code>%s</code>" % ip for ip in added) if added else "") +
                ("\n➖ " + " ".join("<code>%s</code>" % ip for ip in removed) if removed else ""))
    return {"same": "✔️ DNS همین الان هم به‌روزه.", "noip": "⚠️ هنوز IP 90.98 از اسکن‌های همراه اول نیومده.",
            "throttled": "⏳ کمتر از یه دقیقه پیش آپدیت شده.", "skipped": "⏸ DNS خاموشه یا حالتش «هر اپراتور» هست."}.get(st, st)


async def _dns_sync():
    """Background: after an MCI Fastly scan, the DNS name gets exactly the newest 10 MCI IPs."""
    import cfdns
    try:
        st, added, removed = await cfdns.sync_mci()
    except Exception as e:
        log.warning("dns mci: %s", e)
        st, t = "error", "⚠️ آپدیت DNS نشد: " + esc(str(e)[:300])
    else:
        if st != "synced" or db.get_setting("scan_notify", "1") == "0":
            return
        t = _dns_text(st, added, removed)
    for a in C.ADMIN_IDS:
        try:
            await bot.send(a, t, kb([[("🔍 وضعیت DNS", "a:scan:dns")]]))
        except TgError:
            pass


async def on_cleanips(kind, asn, isp, note, rows):
    """A user's scan found clean IPs: tell the admins, grouped by provider and operator."""
    import scanner, cfdns, mcihosts
    if kind == "fastly" and asn == mcihosts.MCI_ASN:
        if mcihosts.enabled():
            asyncio.create_task(_mci_update())
        if cfdns.enabled() and cfdns.mode() == "mci":
            asyncio.create_task(_dns_sync())
    dns = ""
    if kind == "fastly" and rows:  # the operator's record on the DNS name now points at its newest best IP
        try:
            st, old = await cfdns.update(asn, isp, rows[0][0])
            if st == "added":
                dns = "\n\n🌐 <code>" + esc(cfdns.name()) + "</code> ← <code>" + rows[0][0] + "</code>" + \
                      (" (به‌جای <code>" + esc(", ".join(old)) + "</code>)" if old else " (اولین IP این اپراتور)")
        except Exception as e:
            log.warning("cf dns: %s", e)
            dns = "\n\n⚠️ آپدیت DNS نشد: " + esc(str(e)[:200])
    if db.get_setting("scan_notify", "1") == "0":
        return
    lines = []
    for ip, ping, jit, loss in rows[:10]:
        n = db.clean_ip_count(kind, ip)
        lines.append("<code>%s</code>  %sms%s%s%s" % (ip, ping, " ±%s" % jit if jit else "", " · %s%% loss" % loss if loss else "",
                                                     "  👥%d" % n if n > 1 else ""))
    t = ("📡 <b>IP تمیز جدید</b>\n" + scanner.KIND_FA.get(kind, kind) + " · 📶 <b>" + esc(isp) + "</b>" + (" (AS%d)" % asn if asn else "") +
         ("\n✍️ «" + esc(note) + "»" if note else "") + "\n\n" + "\n".join(lines) +
         dns + "\n\n👥 = چند نفر این IP رو تمیز پیدا کردن (۳ روز اخیر)")
    for a in C.ADMIN_IDS:
        try:
            await bot.send(a, t, kb([[("📊 همه‌ی IPهای تمیز", "a:scan:rep")]]))
        except TgError:
            pass


async def on_support(device, text, mid):
    """A message from the app's support page -> every admin; their reply goes back to the app."""
    import hashlib
    tag = "U" + hashlib.sha1(device.encode()).hexdigest()[:6].upper()
    for a in C.ADMIN_IDS:
        try:
            msg = await bot.send(a, f"💬 <b>پیام پشتیبانی از اپ</b> — #{tag}\n\n{esc(text)}\n\n↩️ برای جواب، روی همین پیام ریپلای کن.")
            db.support_map_add(a, msg["message_id"], device)
        except TgError as e:
            log.warning("support to %s: %s", a, e)


async def web_loop():
    """Deletes expired iPhone / web-app configs within ~2 minutes of expiry."""
    import webfree
    await asyncio.sleep(90)
    while True:
        try:
            n = await webfree.cleanup() + await freevpn.cleanup_expired()
            if n:
                log.info("expired configs deleted: %s", n)
        except Exception as e:
            log.warning("web loop: %s", e)
        await asyncio.sleep(120)


async def stats_loop():
    await asyncio.sleep(120)
    while True:
        try:
            await stats.collect()
            db.stats_prune()
        except Exception as e:
            log.warning("stats loop: %s", e)
        await asyncio.sleep(1800)


async def proxy_loop():
    await asyncio.sleep(5)
    try:  # warm the name -> IP cache right after start (it lives in memory)
        await proxies.resolve_hosts([str(p["server"]).lower() for p in db.proxy_latest(400)])
    except Exception as e:
        log.warning("proxy resolve: %s", e)
    await asyncio.sleep(55)
    while True:
        try:
            if proxies.channels():
                await proxies.collect()
            await proxies.resolve_hosts([str(p["server"]).lower() for p in db.proxy_latest(400)])
        except Exception as e:
            log.warning("proxy loop: %s", e)
        await asyncio.sleep(600)


async def maintenance():
    await asyncio.sleep(30)
    while True:
        try:
            if freevpn.FREE:
                creds = await freevpn.ensure_admin(lambda: secrets.token_urlsafe(12))
                if creds:
                    for a in C.ADMIN_IDS:
                        await bot.send(a, "🔑 ادمین فیلترشکن رایگان روی پنل ساخته شد:\n<code>" + esc(creds) + "</code>")
                n = await freevpn.cleanup()
                if n:
                    log.info("cleanup: %s devices", n)
        except Exception as e:
            log.warning("maintenance: %s", e)
        await asyncio.sleep(6 * 3600)


async def auto_fix_loop():
    """Once per panel, by itself: back up the panel (file sent to the admins), then apply the fixes (Gemini/captcha and
    Instagram via WARP, ad blocking). Panels added later get it too. Off with the switch in the 🛠 menu."""
    await asyncio.sleep(20)
    while True:
        try:
            import mcihosts, panelfix
            log.info("auto fix: checking %d panels", len(mcihosts.panels()))
            done = set(json.loads(db.get_setting("fix_auto_done", "[]") or "[]"))
            if db.get_setting("fix_auto", "1") != "0":
                for name, p in mcihosts.panels():
                    if p.url in done:
                        log.info("auto fix: %s already done", name)
                        continue
                    log.info("auto fix: %s starting", name)
                    lines = []
                    for a in C.ADMIN_IDS:
                        try:
                            await bot.send(a, "⏳ دارم از <code>%s</code> پشتیبان می‌گیرم و تغییرات رو اعمال می‌کنم (۱ تا ۲ دقیقه)…" % esc(name))
                        except TgError:
                            pass
                    try:
                        await panelfix.backup(p)
                        base = panelfix.base_backup(p.url)[0]
                        for a in C.ADMIN_IDS:
                            try:
                                await bot.send_document(a, base, filename=os.path.basename(base),
                                                        caption="💾 پشتیبان اولیه‌ی " + esc(name) + " (برای برگردوندن: منوی 🛠)")
                            except Exception:
                                pass
                        ok, why = await panelfix.apply(p)
                        lines.append(("✅ جمنای/کپچا، اینستا و بستن تبلیغات روی <code>%s</code> اعمال شد." % esc(name)) if ok else
                                     ("⚠️ روی <code>%s</code> اعمال نشد و به پشتیبان برگشت: %s" % (esc(name), esc(why))))
                        done.add(p.url)
                    except Exception as e:
                        lines.append("❌ <code>%s</code>: %s (یه ساعت دیگه دوباره امتحان می‌کنم)" % (esc(name), esc(str(e)[:200])))
                    db.set_setting("fix_auto_done", json.dumps(sorted(done)))
                    log.info("auto fix: %s -> %s", name, re.sub(r"<[^>]+>", "", " | ".join(lines)))
                    for a in C.ADMIN_IDS:
                        try:
                            await bot.send(a, "🛠 " + "\n".join(lines), kb([[("🛠 منوی پنل‌ها", "a:fix")]]))
                        except TgError as e:
                            log.warning("auto fix: message to %s: %s", a, e)
        except Exception as e:
            log.warning("auto fix: %s", e)
        await asyncio.sleep(3600)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not bot:
        raise SystemExit("BOT_TOKEN is empty in .env")
    me = await bot.call("getMe")
    log.info("bot @%s started", me.get("username"))
    import webfree
    webfree.BOT_USERNAME = me.get("username", "")
    await bot.call("setMyCommands", commands=[{"command": "start", "description": "منوی اصلی"}])
    srv = await server.serve()
    async with srv:
        server.on_support = on_support
        server.on_cleanips = on_cleanips
        import newsapp
        newsapp.seed()
        newsapp.migrate()
        import popimg
        popimg.seed()
        import bgs
        asyncio.ensure_future(bgs.seed())
        await check_join_rights()
        await asyncio.gather(polling(), maintenance(), proxy_loop(), web_loop(), stats_loop(), auto_fix_loop())


if __name__ == "__main__":
    asyncio.run(main())
