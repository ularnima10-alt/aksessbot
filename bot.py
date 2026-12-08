import os, re, io, base64, json, hmac, hashlib, time, secrets, asyncio, sqlite3
from urllib.parse import parse_qsl, quote
from aiohttp import web
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton as IB,
                           WebAppInfo, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove, FSInputFile, BufferedInputFile)

TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(x) for x in os.environ["ADMIN_IDS"].split(",")}
WEBAPP_URL = os.environ["WEBAPP_URL"]
ORDER_USERNAME = os.environ.get("ORDER_USERNAME", "uzmnv").lstrip("@")
PORT = int(os.environ.get("PORT", 8080))
ADMIN_LIST = [int(x) for x in os.environ["ADMIN_IDS"].split(",")]
BACKUP_CHAT = ADMIN_LIST[0]                       # zaxira shu adminning bot bilan chatiga yuboriladi
BACKUP_EVERY = int(os.environ.get("BACKUP_EVERY", 300))  # soniya

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
DB_PATH = os.environ.get("DB_PATH", "shop.db")
os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)


async def _restore():
    """Baza fayli yo'q bo'lsa (Render qayta ishga tushgan), admin chatidagi pinlangan zaxiradan tiklaydi."""
    tb = Bot(TOKEN)
    try:
        chat = await tb.get_chat(BACKUP_CHAT)
        pm = chat.pinned_message
        d = pm.document if pm else None
        if d and (d.file_name or "").startswith("shop_backup"):
            tmp = DB_PATH + ".restore"
            await tb.download(d.file_id, destination=tmp)
            with open(tmp, "rb") as f: ok_ = f.read(15) == b"SQLite format 3"
            if ok_:
                os.replace(tmp, DB_PATH); print("Baza zaxiradan tiklandi"); return pm.message_id
    except Exception as e: print("Tiklash xatosi:", e)
    finally: await tb.session.close()

BACKUP_MSG = asyncio.run(_restore()) if not os.path.exists(DB_PATH) else None
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY, name TEXT, type TEXT);
CREATE TABLE IF NOT EXISTS variants(id INTEGER PRIMARY KEY, product_id INTEGER, color TEXT, price INTEGER, file_id TEXT);
CREATE TABLE IF NOT EXISTS users(tg_id INTEGER PRIMARY KEY, phone TEXT, name TEXT, username TEXT);
CREATE TABLE IF NOT EXISTS codes(tg_id INTEGER PRIMARY KEY, phone TEXT, code TEXT, ts REAL, tries INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS promos(code TEXT PRIMARY KEY, percent INTEGER);
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, tg_id INTEGER, items TEXT, subtotal INTEGER, discount INTEGER,
  total INTEGER, promo TEXT, status TEXT, lat REAL, lon REAL, created REAL);
CREATE TABLE IF NOT EXISTS help(id INTEGER PRIMARY KEY, tg_id INTEGER, text TEXT, created REAL);
CREATE TABLE IF NOT EXISTS tg_users(tg_id INTEGER PRIMARY KEY, name TEXT, username TEXT, joined REAL, blocked INTEGER DEFAULT 0, balance INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY, tg_id INTEGER, kind TEXT, ref INTEGER, amount INTEGER, status TEXT, file_id TEXT, created REAL);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS channels(chat TEXT PRIMARY KEY, title TEXT, link TEXT);
CREATE TABLE IF NOT EXISTS referrals(invitee INTEGER PRIMARY KEY, inviter INTEGER, created REAL, counted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS likes(tg_id INTEGER, pid INTEGER, created REAL, PRIMARY KEY(tg_id, pid));
CREATE TABLE IF NOT EXISTS photos(id INTEGER PRIMARY KEY, variant_id INTEGER, file_id TEXT);
CREATE TABLE IF NOT EXISTS reviews(id INTEGER PRIMARY KEY, pid INTEGER, order_id INTEGER, tg_id INTEGER, name TEXT,
  rating INTEGER, text TEXT, file_id TEXT, created REAL, UNIQUE(order_id, pid));
""")
for _s in ("ALTER TABLE orders ADD COLUMN pay TEXT DEFAULT 'card'", "ALTER TABLE orders ADD COLUMN paid INTEGER DEFAULT 0",
           "ALTER TABLE promos ADD COLUMN owner INTEGER", "ALTER TABLE promos ADD COLUMN uses_left INTEGER", "ALTER TABLE promos ADD COLUMN expires REAL"):
    try: db.execute(_s)
    except sqlite3.OperationalError: pass
db.commit()
BK = {"m": os.path.getmtime(DB_PATH), "msg": BACKUP_MSG}
os.makedirs("cache", exist_ok=True)

STATUS = {"awaiting_location": "📍 Lokatsiya kutilmoqda", "awaiting_payment": "💳 To'lov kutilmoqda / tekshirilmoqda",
          "new": "🕐 Qabul qilindi", "collecting": "📦 Buyurtma yig'ilyapti", "delivering": "🚚 Yetkazib berilyapti",
          "ready": "✅ Buyurtmani olishingiz mumkin", "done": "🎁 Topshirildi", "cancelled": "❌ Bekor qilindi"}
ADM = F.from_user.id.in_(ADMINS)
PER = 8


def fmt(n): return f"{int(n):,}".replace(",", " ") + " so'm"
def esc(s): return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
def mention(u): return f'<a href="tg://user?id={u["tg_id"]}">{esc(u["name"])}</a>' + (f' (@{u["username"]})' if u["username"] else "")
def q1(sql, *a): return db.execute(sql, a).fetchone()
def run(sql, *a):
    cur = db.execute(sql, a); db.commit(); return cur
def gset(k):
    r = q1("SELECT v FROM settings WHERE k=?", k); return r["v"] if r else ""
def digits(s): return int(re.sub(r"\D", "", str(s or "")) or 0)
def kbd(*rows): return InlineKeyboardMarkup(inline_keyboard=list(rows))
def B(t, d): return IB(text=t, callback_data=d)
def who(uid):
    r = q1("SELECT * FROM tg_users WHERE tg_id=?", uid)
    return mention(r) if r else f'<a href="tg://user?id={uid}">{uid}</a>'


class Add(StatesGroup): name = State(); type = State(); color = State(); photo = State(); price = State()
class PromoAdd(StatesGroup): code = State(); percent = State()
class Reply(StatesGroup): text = State()
class SetVal(StatesGroup): value = State()
class Bc(StatesGroup): msg = State()
class BalEdit(StatesGroup): amount = State()
class UserMsg(StatesGroup): text = State()
class ChanAdd(StatesGroup): chat = State()


def admin_kb():
    return kbd([B("➕ Tovar qo'shish", "add")], [B("📋 Tovarlar / o'chirish", "list")],
               [B("🎟 Promo kod yaratish", "promo_add")], [B("🎟 Promo kodlar", "promo_list")],
               [B("💳 To'lov sozlamalari", "pset")], [B("👥 Foydalanuvchilar", "users:0")],
               [B("📢 Rassilka", "bc")], [B("🔒 Majburiy obuna", "subs")], [B("🤝 Referal sozlamalari", "refset")])


# ---------- Foydalanuvchini qayd etish, bloklash, majburiy obuna ----------
async def touch(uid, name, username):
    if q1("SELECT 1 FROM tg_users WHERE tg_id=?", uid):
        run("UPDATE tg_users SET name=?, username=? WHERE tg_id=?", name, username, uid); return False
    run("INSERT INTO tg_users(tg_id,name,username,joined) VALUES(?,?,?,?)", uid, name, username, time.time())
    if uid in ADMINS: return True
    for a in ADMINS:
        try:
            await bot.send_message(a, f"🆕 <b>Yangi foydalanuvchi</b>\n👤 {esc(name)}\n🔗 {('@' + username) if username else '—'}\n🆔 <code>{uid}</code>")
        except Exception: pass
    return True


def rint(k, d):
    try: return int(gset(k))
    except Exception: return d

BOTU = {}
async def botname():
    if "u" not in BOTU: BOTU["u"] = (await bot.me()).username
    return BOTU["u"]

async def reg_ref(u, text):
    arg = text.split(maxsplit=1)[1] if " " in text else ""
    if not (arg.startswith("ref_") and arg[4:].isdigit()): return
    inv = int(arg[4:])
    if inv == u.id or not q1("SELECT 1 FROM tg_users WHERE tg_id=?", inv) or q1("SELECT 1 FROM referrals WHERE invitee=?", u.id): return
    run("INSERT INTO referrals(invitee,inviter,created) VALUES(?,?,?)", u.id, inv, time.time())
    try: await bot.send_message(inv, f"👋 {esc(u.full_name)} sizning havolangiz orqali botga qo'shildi. U birinchi buyurtmasini olgach, sizga hisoblanadi.")
    except Exception: pass

def ref_stats(uid):
    N = rint("ref_count", 5); rep_ = gset("ref_repeat") != "0"
    tot = q1("SELECT COUNT(*) n FROM referrals WHERE inviter=? AND counted=1", uid)["n"]
    inv = q1("SELECT COUNT(*) n FROM referrals WHERE inviter=?", uid)["n"]
    codes = [{"code": c["code"], "percent": c["percent"], "until": time.strftime("%d.%m.%Y", time.localtime(c["expires"])) if c["expires"] else "—"}
             for c in db.execute("SELECT * FROM promos WHERE owner=? AND uses_left>0 AND (expires IS NULL OR expires>?)", (uid, time.time()))]
    return {"need": N, "count": (tot % N) if rep_ else min(tot, N), "percent": rint("ref_percent", 10), "days": rint("ref_days", 30),
            "invited": inv, "total": tot, "codes": codes}

async def ref_progress(uid):
    r = q1("SELECT * FROM referrals WHERE invitee=? AND counted=0", uid)
    if not r: return
    run("UPDATE referrals SET counted=1 WHERE invitee=?", uid)
    inv = r["inviter"]; N = rint("ref_count", 5); pct = rint("ref_percent", 10); days = rint("ref_days", 30)
    tot = q1("SELECT COUNT(*) n FROM referrals WHERE inviter=? AND counted=1", inv)["n"]
    rep_ = gset("ref_repeat") != "0"
    reward = (tot % N == 0) if rep_ else (tot == N)
    shown = N if reward else ((tot % N) if rep_ else min(tot, N))
    text = f"🎉 Do'stingiz birinchi buyurtmasini oldi! Hisoblangan: <b>{shown}/{N}</b>"
    if reward:
        code = "REF" + secrets.token_hex(3).upper(); exp = time.time() + days * 86400
        run("INSERT INTO promos(code,percent,owner,uses_left,expires) VALUES(?,?,?,?,?)", code, pct, inv, 1, exp)
        text += (f"\n\n🎁 Sovg'a: <b>{pct}%</b> li shaxsiy promo kod\n<code>{code}</code>\n"
                 f"Muddati: {time.strftime('%d.%m.%Y', time.localtime(exp))} gacha. Savatda kiriting, bir marta ishlaydi.")
        for a in ADMINS:
            try: await bot.send_message(a, f"🎁 {who(inv)} {N} ta do'st taklif qildi va {pct}% promo kod oldi: <code>{code}</code>")
            except Exception: pass
    try: await bot.send_message(inv, text)
    except Exception: pass

def promo_check(r, uid):
    if not r: return "Promo kod topilmadi"
    if r["owner"] and r["owner"] != uid: return "Bu promo kod sizga tegishli emas"
    if r["expires"] and r["expires"] < time.time(): return "Promo kod muddati tugagan"
    if r["uses_left"] is not None and r["uses_left"] <= 0: return "Promo kod allaqachon ishlatilgan"
    return None


async def unsubscribed(uid):
    out = []
    for c in db.execute("SELECT * FROM channels").fetchall():
        try:
            m = await bot.get_chat_member(int(c["chat"]), uid)
            if m.status in ("left", "kicked") or (m.status == "restricted" and not m.is_member): out.append(dict(c))
        except Exception: pass
    return out


async def send_gate(uid, miss):
    rows = [[IB(text=f"📢 {c['title']}", url=c["link"])] for c in miss] + [[B("✅ Tekshirish", "chk_sub")]]
    await bot.send_message(uid, "Kechirasiz, siz kanallarga obuna bo'lmagansiz ❌\nBotdan foydalanish uchun kanallarga obuna bo'ling va «Tekshirish» ni bosing.",
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


class Gate(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = event.from_user
        msg = event if isinstance(event, Message) else event.message
        if not u or u.is_bot or not msg or msg.chat.type != "private": return await handler(event, data)
        isnew = await touch(u.id, u.full_name, u.username)
        if isnew and isinstance(event, Message) and (event.text or "").startswith("/start "): await reg_ref(u, event.text)
        if u.id in ADMINS: return await handler(event, data)
        r = q1("SELECT blocked FROM tg_users WHERE tg_id=?", u.id)
        if r and r["blocked"]:
            if isinstance(event, CallbackQuery): await event.answer("🚫 Siz bloklangansiz", show_alert=True)
            else: await event.answer("🚫 Siz bloklangansiz.")
            return
        if not (isinstance(event, CallbackQuery) and event.data == "chk_sub"):
            miss = await unsubscribed(u.id)
            if miss:
                await send_gate(u.id, miss)
                if isinstance(event, CallbackQuery): await event.answer()
                return
        return await handler(event, data)

dp.message.outer_middleware(Gate())
dp.callback_query.outer_middleware(Gate())


async def open_shop(m):
    await m.answer("Aksesuarlar do'koniga xush kelibsiz! 👇",
                   reply_markup=kbd([IB(text="🛍 Do'konni ochish", web_app=WebAppInfo(url=WEBAPP_URL)), B("🤝 Referal", "ref")]))

@dp.callback_query(F.data == "ref")
async def ref_info(c: CallbackQuery):
    uid = c.from_user.id; st = ref_stats(uid); link = f"https://t.me/{await botname()}?start=ref_{uid}"
    text = (f"🤝 <b>Do'stlarni taklif qiling — {st['percent']}% promo kod yuting!</b>\n\n"
            f"Do'stingiz sizning havolangiz orqali botga kirib, <b>birinchi buyurtmasini olsa</b> sizga hisoblanadi. "
            f"{st['need']} ta do'st uchun {st['percent']}% li shaxsiy promo kod beriladi ({st['days']} kun amal qiladi, bir marta ishlaydi).\n\n"
            f"👥 Hisoblangan: <b>{st['count']}/{st['need']}</b> · Taklif qilinganlar: {st['invited']} ta\n\n🔗 Sizning havolangiz:\n<code>{link}</code>")
    if st["codes"]: text += "\n\n🎟 Promo kodlaringiz:\n" + "\n".join(f"<code>{x['code']}</code> — −{x['percent']}% ({x['until']} gacha)" for x in st["codes"])
    share = "https://t.me/share/url?url=" + quote(link) + "&text=" + quote("Aksesuarlar do'koni 🛍 Shu havola orqali kiring!")
    await c.message.answer(text, reply_markup=kbd([IB(text="📤 Do'stlarga yuborish", url=share)])); await c.answer()

@dp.message(CommandStart())
async def start(m: Message): await open_shop(m)

@dp.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear(); await m.answer("Bekor qilindi.")

@dp.message(Command("admin"), ADM)
async def admin(m: Message): await m.answer("Admin panel:", reply_markup=admin_kb())

@dp.callback_query(F.data == "adm", ADM)
async def adm(c: CallbackQuery):
    await c.message.edit_text("Admin panel:", reply_markup=admin_kb()); await c.answer()

@dp.callback_query(F.data == "chk_sub")
async def chk_sub(c: CallbackQuery):
    if c.from_user.id not in ADMINS and await unsubscribed(c.from_user.id):
        return await c.answer("Hali obuna bo'lmagansiz ❌", show_alert=True)
    await c.answer("✅ Rahmat!"); await open_shop(c.message)


# ---------- Admin: tovarlar ----------
@dp.callback_query(F.data == "add", ADM)
async def add_start(c: CallbackQuery, state: FSMContext):
    await state.set_state(Add.name); await c.message.answer("1️⃣ Tovar nomini yozing:"); await c.answer()

@dp.message(Add.name)
async def p_name(m: Message, state: FSMContext):
    await state.update_data(name=m.text); await state.set_state(Add.type)
    await m.answer("2️⃣ Tovar turini yozing (Soat, Kamar, Hamyon...):")

@dp.message(Add.type)
async def p_type(m: Message, state: FSMContext):
    d = await state.get_data()
    cur = run("INSERT INTO products(name,type) VALUES(?,?)", d["name"], m.text)
    await state.update_data(pid=cur.lastrowid); await state.set_state(Add.color)
    await m.answer("3️⃣ Variant rangini yozing:")

@dp.message(Add.color)
async def v_color(m: Message, state: FSMContext):
    await state.update_data(color=m.text, photos=[], last_mg=None); await state.set_state(Add.photo)
    await m.answer("4️⃣ Variant rasmlarini yuboring — xohlagancha ko'p (alohida yoki albom qilib). Tugagach «✅ Rasmlar tayyor» ni bosing.")

@dp.message(Add.photo, F.photo)
async def v_photo(m: Message, state: FSMContext):
    d = await state.get_data(); ph = d.get("photos", []); ph.append(m.photo[-1].file_id)
    await state.update_data(photos=ph)
    if m.media_group_id and m.media_group_id == d.get("last_mg"): return
    await state.update_data(last_mg=m.media_group_id)
    await m.answer("✅ Rasm qabul qilindi. Yana yuborishingiz yoki tugatishingiz mumkin.", reply_markup=kbd([B("✅ Rasmlar tayyor", "pdone")]))

@dp.callback_query(F.data == "pdone", ADM)
async def photos_done(c: CallbackQuery, state: FSMContext):
    n = len((await state.get_data()).get("photos", []))
    if not n: return await c.answer("Kamida 1 ta rasm yuboring", show_alert=True)
    await state.set_state(Add.price)
    await c.message.answer(f"🖼 {n} ta rasm saqlandi.\n5️⃣ Narxini yozing (faqat raqam, masalan: 85000):"); await c.answer()

@dp.message(Add.price)
async def v_price(m: Message, state: FSMContext):
    n = digits(m.text)
    if not n: return await m.answer("Faqat raqam yozing, masalan: 85000")
    d = await state.get_data()
    ph = d["photos"]
    vid = run("INSERT INTO variants(product_id,color,price,file_id) VALUES(?,?,?,?)", d["pid"], d["color"], n, ph[0]).lastrowid
    for f in ph: run("INSERT INTO photos(variant_id,file_id) VALUES(?,?)", vid, f)
    await m.answer("Variant saqlandi ✅", reply_markup=kbd([B("➕ Yana variant", "more")], [B("✅ Tayyor", "done")]))

@dp.callback_query(F.data == "more", ADM)
async def more(c: CallbackQuery, state: FSMContext):
    await state.set_state(Add.color); await c.message.answer("Yangi variant rangini yozing:"); await c.answer()

@dp.callback_query(F.data == "done", ADM)
async def done(c: CallbackQuery, state: FSMContext):
    await state.clear(); await c.message.answer("Tovar mini ilovaga qo'shildi 🎉", reply_markup=admin_kb()); await c.answer()

@dp.callback_query(F.data == "list", ADM)
async def list_products(c: CallbackQuery):
    rows = db.execute("SELECT * FROM products").fetchall()
    if not rows: await c.message.answer("Hozircha tovar yo'q.")
    for r in rows:
        n = q1("SELECT COUNT(*) n FROM variants WHERE product_id=?", r["id"])["n"]
        await c.message.answer(f"{esc(r['name'])} ({esc(r['type'])}) — {n} variant", reply_markup=kbd([B("🗑 O'chirish", f"del:{r['id']}")]))
    await c.answer()

@dp.callback_query(F.data.startswith("del:"), ADM)
async def delete(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    run("DELETE FROM photos WHERE variant_id IN (SELECT id FROM variants WHERE product_id=?)", pid)
    run("DELETE FROM reviews WHERE pid=?", pid); run("DELETE FROM likes WHERE pid=?", pid); run("DELETE FROM variants WHERE product_id=?", pid); run("DELETE FROM products WHERE id=?", pid)
    await c.message.edit_text("O'chirildi 🗑"); await c.answer()


# ---------- Admin: promo kodlar ----------
@dp.callback_query(F.data == "promo_add", ADM)
async def promo_add(c: CallbackQuery, state: FSMContext):
    await state.set_state(PromoAdd.code); await c.message.answer("Promo kod matnini yozing (masalan: YANGI10):"); await c.answer()

@dp.message(PromoAdd.code)
async def promo_code(m: Message, state: FSMContext):
    code = re.sub(r"\s", "", (m.text or "")).upper()
    if not code: return await m.answer("Kodni yozing.")
    await state.update_data(code=code); await state.set_state(PromoAdd.percent); await m.answer("Necha foiz chegirma? (1–90):")

@dp.message(PromoAdd.percent)
async def promo_percent(m: Message, state: FSMContext):
    n = digits(m.text)
    if not 1 <= n <= 90: return await m.answer("1 dan 90 gacha son yozing.")
    d = await state.get_data(); run("REPLACE INTO promos(code,percent) VALUES(?,?)", d["code"], n); await state.clear()
    await m.answer(f"Promo kod yaratildi: <b>{d['code']}</b> — {n}% 🎟", reply_markup=admin_kb())

@dp.callback_query(F.data == "promo_list", ADM)
async def promo_list(c: CallbackQuery):
    rows = db.execute("SELECT * FROM promos WHERE owner IS NULL").fetchall()
    if not rows: await c.message.answer("Promo kod yo'q.")
    for r in rows:
        await c.message.answer(f"<b>{esc(r['code'])}</b> — {r['percent']}%", reply_markup=kbd([B("🗑 O'chirish", f"pdel:{r['code']}")]))
    await c.answer()

@dp.callback_query(F.data.startswith("pdel:"), ADM)
async def promo_del(c: CallbackQuery):
    run("DELETE FROM promos WHERE code=?", c.data.split(":", 1)[1]); await c.message.edit_text("O'chirildi 🗑"); await c.answer()


# ---------- Admin: to'lov sozlamalari ----------
PSET = {"ref_count": "👥 Necha do'st taklif qilsa promo kod berilsin? (raqam, masalan 5):",
        "ref_percent": "🎟 Necha foiz chegirma? (1–90):",
        "ref_days": "⏳ Promo kod necha kun amal qilsin? (raqam, masalan 30):",
        "card_number": "💳 Karta raqamini yozing (masalan: 8600 1234 5678 9012):",
        "card_holder": "👤 Karta egasining ism-familiyasini yozing:",
        "card_system": "🏦 To'lov tizimini yozing (masalan: Uzcard / Humo / Click):"}

@dp.callback_query(F.data == "pset", ADM)
async def pset(c: CallbackQuery):
    t = (f"💳 <b>To'lov sozlamalari</b>\n\nKarta: <code>{esc(gset('card_number')) or '—'}</code>\n"
         f"Ism familiya: {esc(gset('card_holder')) or '—'}\nTo'lov tizimi: {esc(gset('card_system')) or '—'}")
    await c.message.answer(t, reply_markup=kbd([B("💳 Karta raqami", "pset:card_number")], [B("👤 Ism familiya", "pset:card_holder")],
                                               [B("🏦 To'lov tizimi", "pset:card_system")]))
    await c.answer()

@dp.callback_query(F.data.startswith("pset:"), ADM)
async def pset_key(c: CallbackQuery, state: FSMContext):
    k = c.data.split(":")[1]; await state.set_state(SetVal.value); await state.update_data(k=k)
    await c.message.answer(PSET[k]); await c.answer()

@dp.message(SetVal.value)
async def pset_val(m: Message, state: FSMContext):
    d = await state.get_data(); val = (m.text or "").strip(); isref = d["k"].startswith("ref_")
    if isref:
        n = digits(val)
        if not n: return await m.answer("Faqat raqam yozing.")
        val = str(min(n, 90) if d["k"] == "ref_percent" else n)
    await state.clear()
    run("REPLACE INTO settings VALUES(?,?)", d["k"], val)
    back = B("🤝 Referal sozlamalari", "refset") if isref else B("💳 To'lov sozlamalari", "pset")
    await m.answer("Saqlandi ✅", reply_markup=kbd([back], [B("⬅️ Admin menyu", "adm")]))

@dp.callback_query(F.data == "refset", ADM)
async def refset(c: CallbackQuery):
    rt = "Ha" if gset("ref_repeat") != "0" else "Yo'q"
    t = (f"🤝 <b>Referal sozlamalari</b>\n\nDo'stlar soni: <b>{rint('ref_count', 5)}</b>\nChegirma: <b>{rint('ref_percent', 10)}%</b>\n"
         f"Promo muddati: <b>{rint('ref_days', 30)} kun</b>\nTakroriy (har {rint('ref_count', 5)} ta do'st uchun yangi kod): <b>{rt}</b>")
    await c.message.answer(t, reply_markup=kbd([B("👥 Do'stlar soni", "pset:ref_count")], [B("🎟 Chegirma foizi", "pset:ref_percent")],
                           [B("⏳ Promo muddati", "pset:ref_days")], [B("🔁 Takroriyni almashtirish", "reftog")], [B("⬅️ Admin menyu", "adm")]))
    await c.answer()

@dp.callback_query(F.data == "reftog", ADM)
async def reftog(c: CallbackQuery):
    run("REPLACE INTO settings VALUES(?,?)", "ref_repeat", "0" if gset("ref_repeat") != "0" else "1"); await refset(c)


# ---------- To'lov: rekvizit, chek, tasdiqlash ----------
def card_text(amount):
    return (f"💳 Karta: <code>{esc(gset('card_number'))}</code> <i>(bosib nusxalang)</i>\n👤 {esc(gset('card_holder'))}\n🏦 {esc(gset('card_system'))}\n\n"
            f"💰 Summa: <b>{fmt(amount)}</b>\n⚠️ Faqat <b>shu summani</b> yuboring — kam yoki ko'p emas. So'ng to'lov <b>chekini rasm</b> qilib shu chatga yuboring.")

async def ask_payment(uid, amount, title, kind, ref):
    if not gset("card_number"):
        for a in ADMINS:
            try: await bot.send_message(a, "⚠️ To'lov kartasi kiritilmagan! /admin → 💳 To'lov sozlamalari")
            except Exception: pass
        return False
    if kind == "topup": run("UPDATE payments SET status='cancelled' WHERE tg_id=? AND kind='topup' AND status='awaiting'", uid)
    run("INSERT INTO payments(tg_id,kind,ref,amount,status,created) VALUES(?,?,?,?,?,?)", uid, kind, ref, amount, "awaiting", time.time())
    await bot.send_message(uid, f"{title}\n\n{card_text(amount)}")
    return True

def cancel_order(oid):
    o = q1("SELECT * FROM orders WHERE id=?", oid)
    if not o or o["status"] == "cancelled": return
    if o["pay"] == "balance" and o["paid"]: run("UPDATE tg_users SET balance=balance+? WHERE tg_id=?", o["total"], o["tg_id"])
    run("UPDATE orders SET status='cancelled', paid=0 WHERE id=?", oid)
    if o["promo"]: run("UPDATE promos SET uses_left=uses_left+1 WHERE code=? AND uses_left IS NOT NULL", o["promo"])
    run("UPDATE payments SET status='cancelled' WHERE kind='order' AND ref=? AND status IN ('awaiting','checking')", oid)

def order_text(o, u):
    items = "\n".join(f"• {esc(i['name'])} ({esc(i['color'])}) × {i['qty']} = {fmt(i['price'] * i['qty'])}" for i in json.loads(o["items"]))
    promo = f"\n🎟 Promo: {esc(o['promo'])} (−{fmt(o['discount'])})" if o["promo"] else ""
    pay = "💰 Balansdan to'langan" if o["pay"] == "balance" else "💳 Karta orqali (tasdiqlangan)"
    return (f"🆕 <b>Buyurtma #{o['id']}</b>\n👤 {mention(u)}\n📞 {esc(u['phone'])}\n\n{items}{promo}\n\n{pay}\n💰 <b>Jami: {fmt(o['total'])}</b>")

def status_kb(oid):
    b = lambda t, s: B(t, f"st:{oid}:{s}")
    return kbd([b("📦 Yig'ilyapti", "collecting"), b("🚚 Yetkazilyapti", "delivering")], [b("✅ Olish mumkin", "ready"), b("🎁 Topshirildi", "done")], [b("❌ Bekor", "cancelled")])

async def notify_order(oid):
    o = q1("SELECT * FROM orders WHERE id=?", oid); u = q1("SELECT * FROM users WHERE tg_id=?", o["tg_id"])
    for a in ADMINS:
        try:
            await bot.send_message(a, order_text(o, u), reply_markup=status_kb(oid))
            if o["lat"] is not None: await bot.send_location(a, o["lat"], o["lon"])
        except Exception: pass

@dp.callback_query(F.data.startswith("pay:"), ADM)
async def pay_cb(c: CallbackQuery):
    _, act, pid = c.data.split(":"); p = q1("SELECT * FROM payments WHERE id=?", int(pid))
    if not p or p["status"] != "checking": return await c.answer("Bu to'lov allaqachon ko'rib chiqilgan", show_alert=True)
    uid = p["tg_id"]
    if act == "ok":
        run("UPDATE payments SET status='approved' WHERE id=?", p["id"])
        if p["kind"] == "order":
            run("UPDATE orders SET status='new', paid=1 WHERE id=?", p["ref"])
            await bot.send_message(uid, f"✅ To'lov tasdiqlandi! Buyurtma #{p['ref']} qabul qilindi.")
            await notify_order(p["ref"])
        else:
            run("UPDATE tg_users SET balance=balance+? WHERE tg_id=?", p["amount"], uid)
            await bot.send_message(uid, f"✅ Balansingiz {fmt(p['amount'])} ga to'ldirildi.")
        mark = "✅ Bajarildi"
    elif act == "no":
        run("UPDATE payments SET status='awaiting' WHERE id=?", p["id"])
        await bot.send_message(uid, f"❌ <b>To'lov bajarilmadi</b> (summa kam yoki chek noto'g'ri).\n\n{card_text(p['amount'])}")
        mark = "❌ Bajarilmadi"
    else:
        run("UPDATE payments SET status='cancelled' WHERE id=?", p["id"])
        if p["kind"] == "order": cancel_order(p["ref"])
        await bot.send_message(uid, "🗑 So'rovingiz bekor qilindi.")
        mark = "🗑 Bekor qilindi"
    try: await c.message.edit_caption(caption=c.message.html_text + f"\n\n<b>{mark}</b>", reply_markup=None)
    except Exception: pass
    await c.answer()

@dp.callback_query(F.data.startswith("st:"), ADM)
async def set_status(c: CallbackQuery):
    _, oid, st = c.data.split(":"); oid = int(oid)
    if st == "cancelled": cancel_order(oid)
    else: run("UPDATE orders SET status=? WHERE id=?", st, oid)
    o = q1("SELECT * FROM orders WHERE id=?", oid)
    if st == "done": await ref_progress(o["tg_id"])
    try:
        if st == "done":
            await bot.send_message(o["tg_id"], f"🎉 Buyurtma #{oid} topshirildi! Tovarni baholang — boshqa xaridorlarga yordam bo'ladi ⭐",
                                   reply_markup=kbd([IB(text="⭐ Baholash", web_app=WebAppInfo(url=f"{WEBAPP_URL.rstrip('/')}/?r={oid}"))]))
        else: await bot.send_message(o["tg_id"], f"Buyurtma #{oid}: <b>{STATUS[st]}</b>")
    except Exception: pass
    await c.answer(f"#{oid}: {STATUS[st]}")


@dp.callback_query(F.data.startswith("rvdel:"), ADM)
async def rv_del(c: CallbackQuery):
    run("DELETE FROM reviews WHERE id=?", int(c.data[6:]))
    try: await c.message.edit_reply_markup(reply_markup=None)
    except Exception: pass
    await c.answer("Sharh o'chirildi 🗑", show_alert=True)


# ---------- Admin: yordam javobi ----------
@dp.callback_query(F.data.startswith("hr:"), ADM)
async def help_reply(c: CallbackQuery, state: FSMContext):
    await state.set_state(Reply.text); await state.update_data(hid=int(c.data[3:]))
    await c.message.answer("Javobingizni yozing:"); await c.answer()

@dp.message(Reply.text)
async def help_send(m: Message, state: FSMContext):
    h = q1("SELECT * FROM help WHERE id=?", (await state.get_data())["hid"]); await state.clear()
    try: await bot.send_message(h["tg_id"], f"💬 <b>Admin javobi:</b>\n{esc(m.text)}"); await m.answer("Yuborildi ✅")
    except Exception: await m.answer("Yuborib bo'lmadi.")


# ---------- Admin: foydalanuvchilar ----------
USQL = """SELECT t.*, COALESCE(o.cnt,0) cnt, COALESCE(o.sm,0) sm FROM tg_users t
LEFT JOIN (SELECT tg_id, COUNT(*) cnt, SUM(total) sm FROM orders WHERE status IN ('new','collecting','delivering','ready') GROUP BY tg_id) o ON o.tg_id=t.tg_id"""

async def show(c, text, markup):
    try: await c.message.edit_text(text, reply_markup=markup)
    except Exception: await c.message.answer(text, reply_markup=markup)

@dp.callback_query(F.data.startswith("users:"), ADM)
async def users_list(c: CallbackQuery):
    page = int(c.data.split(":")[1]); total = q1("SELECT COUNT(*) n FROM tg_users")["n"]
    rows = db.execute(USQL + " ORDER BY cnt DESC, sm DESC, t.joined DESC LIMIT ? OFFSET ?", (PER, page * PER)).fetchall()
    btn = [[B(f"{page * PER + i + 1}. {r['name'][:18]} · {r['cnt']} ta · {fmt(r['sm'])}{' 🚫' if r['blocked'] else ''}", f"u:{r['tg_id']}:{page}")]
           for i, r in enumerate(rows)]
    nav = ([B("⬅️", f"users:{page - 1}")] if page > 0 else []) + ([B("➡️", f"users:{page + 1}")] if (page + 1) * PER < total else [])
    await show(c, f"👥 <b>Foydalanuvchilar: {total}</b>\n<i>Ko'p buyurtma bergan tepada</i>", kbd(*btn, nav, [B("⬅️ Admin menyu", "adm")]))
    await c.answer()

def user_card(uid, page):
    t = q1(USQL + " WHERE t.tg_id=?", uid)
    if not t: return "Topilmadi", kbd([B("⬅️ Ro'yxat", f"users:{page}")])
    r = q1("SELECT phone FROM users WHERE tg_id=?", uid)
    rf = q1("SELECT COUNT(*) a, COALESCE(SUM(counted),0) b FROM referrals WHERE inviter=?", uid)
    text = (f"👤 {mention(t)}\n🆔 <code>{uid}</code>\n📞 {esc(r['phone']) if r else '—'}\n"
            f"📅 Qo'shilgan: {time.strftime('%d.%m.%Y', time.localtime(t['joined'] or 0))}\n"
            f"🛒 Buyurtmalar: <b>{t['cnt']}</b> ta, jami {fmt(t['sm'])}\n💰 Balans: <b>{fmt(t['balance'])}</b>\n🤝 Taklif: {rf['a']} ta (hisoblangan {rf['b']})\n"
            f"{'🚫 Bloklangan' if t['blocked'] else '✅ Faol'}")
    return text, kbd([B("✅ Blokdan chiqarish" if t["blocked"] else "🚫 Bloklash", f"ub:{uid}:{page}")],
                     [B("➕ Balans qo'shish", f"bp:{uid}:{page}"), B("➖ Balans ayirish", f"bm:{uid}:{page}")],
                     [B("✉️ Xabar yuborish", f"um:{uid}")], [B("⬅️ Ro'yxat", f"users:{page}")])

@dp.callback_query(F.data.startswith("u:"), ADM)
async def user_open(c: CallbackQuery):
    _, uid, page = c.data.split(":"); t, k = user_card(int(uid), int(page)); await show(c, t, k); await c.answer()

@dp.callback_query(F.data.startswith("ub:"), ADM)
async def user_block(c: CallbackQuery):
    _, uid, page = c.data.split(":")
    run("UPDATE tg_users SET blocked=1-blocked WHERE tg_id=?", int(uid))
    t, k = user_card(int(uid), int(page)); await show(c, t, k); await c.answer("Bajarildi")

@dp.callback_query(F.data.startswith(("bp:", "bm:")), ADM)
async def bal_start(c: CallbackQuery, state: FSMContext):
    k, uid, page = c.data.split(":")
    await state.set_state(BalEdit.amount); await state.update_data(uid=int(uid), sign=1 if k == "bp" else -1, page=int(page))
    await c.message.answer("Summani yozing (faqat raqam, so'mda):"); await c.answer()

@dp.message(BalEdit.amount)
async def bal_apply(m: Message, state: FSMContext):
    n = digits(m.text)
    if not n: return await m.answer("Faqat raqam yozing.")
    d = await state.get_data(); await state.clear()
    if d["sign"] > 0: run("UPDATE tg_users SET balance=balance+? WHERE tg_id=?", n, d["uid"])
    else: run("UPDATE tg_users SET balance=MAX(0,balance-?) WHERE tg_id=?", n, d["uid"])
    bal = q1("SELECT balance FROM tg_users WHERE tg_id=?", d["uid"])["balance"]
    try: await bot.send_message(d["uid"], ("➕ Balansingiz to'ldirildi" if d["sign"] > 0 else "➖ Balansingizdan yechildi") + f": {fmt(n)}\nJoriy balans: <b>{fmt(bal)}</b>")
    except Exception: pass
    t, k = user_card(d["uid"], d["page"]); await m.answer(t, reply_markup=k)

@dp.callback_query(F.data.startswith("um:"), ADM)
async def user_msg_start(c: CallbackQuery, state: FSMContext):
    await state.set_state(UserMsg.text); await state.update_data(uid=int(c.data[3:]))
    await c.message.answer("Foydalanuvchiga yuboriladigan xabarni yozing:"); await c.answer()

@dp.message(UserMsg.text)
async def user_msg_send(m: Message, state: FSMContext):
    d = await state.get_data(); await state.clear()
    try: await bot.send_message(d["uid"], f"💬 <b>Admin:</b>\n{esc(m.text)}"); await m.answer("Yuborildi ✅")
    except Exception: await m.answer("Yuborib bo'lmadi.")


# ---------- Admin: rassilka ----------
@dp.callback_query(F.data == "bc", ADM)
async def bc_start(c: CallbackQuery, state: FSMContext):
    await state.set_state(Bc.msg)
    await c.message.answer("📢 Rassilka xabarini yuboring (matn, rasm, video — hammasi bo'ladi).\nBekor qilish: /cancel"); await c.answer()

@dp.message(Bc.msg)
async def bc_msg(m: Message, state: FSMContext):
    await state.update_data(cid=m.chat.id, mid=m.message_id)
    n = q1("SELECT COUNT(*) n FROM tg_users WHERE blocked=0")["n"]
    await m.answer(f"Yuqoridagi xabar <b>{n}</b> ta foydalanuvchiga yuboriladi. Tasdiqlaysizmi?",
                   reply_markup=kbd([B("✅ Yuborish", "bcgo"), B("❌ Bekor", "bcno")]))

@dp.callback_query(F.data == "bcno", ADM)
async def bc_no(c: CallbackQuery, state: FSMContext):
    await state.clear(); await c.message.edit_text("Bekor qilindi."); await c.answer()

@dp.callback_query(F.data == "bcgo", ADM)
async def bc_go(c: CallbackQuery, state: FSMContext):
    d = await state.get_data(); await state.clear()
    if not d: return await c.answer("Xabar topilmadi", show_alert=True)
    asyncio.create_task(do_bc(c.from_user.id, d["cid"], d["mid"]))
    await c.message.edit_text("📤 Yuborish boshlandi..."); await c.answer()

async def do_bc(admin_id, cid, mid):
    ok = bad = 0
    for r in db.execute("SELECT tg_id FROM tg_users WHERE blocked=0").fetchall():
        try: await bot.copy_message(r["tg_id"], cid, mid); ok += 1
        except Exception: bad += 1
        await asyncio.sleep(0.05)
    await bot.send_message(admin_id, f"📢 Rassilka tugadi.\n✅ Yetib bordi: {ok}\n❌ Yetmadi: {bad}")


# ---------- Admin: majburiy obuna ----------
@dp.callback_query(F.data == "subs", ADM)
async def subs(c: CallbackQuery):
    rows = db.execute("SELECT * FROM channels").fetchall()
    t = "🔒 <b>Majburiy obuna</b>\n" + ("\n".join(f"• {esc(r['title'])} — {r['link']}" for r in rows) if rows else "Kanal qo'shilmagan (obuna talab qilinmaydi).")
    await show(c, t, kbd(*[[B(f"🗑 {r['title'][:25]}", f"sdel:{r['chat']}")] for r in rows], [B("➕ Kanal qo'shish", "sadd")], [B("⬅️ Admin menyu", "adm")]))
    await c.answer()

@dp.callback_query(F.data == "sadd", ADM)
async def sadd(c: CallbackQuery, state: FSMContext):
    await state.set_state(ChanAdd.chat)
    await c.message.answer("Kanal @username ini yuboring (masalan: @mening_kanalim).\n⚠️ Avval botni shu kanalga <b>admin</b> qilib qo'shing."); await c.answer()

@dp.message(ChanAdd.chat)
async def chan_add(m: Message, state: FSMContext):
    ch = (m.text or "").strip().split("/")[-1].lstrip("@")
    try:
        chat = await bot.get_chat("@" + ch)
        me = await bot.get_chat_member(chat.id, bot.id)
        if me.status not in ("administrator", "creator") or not chat.username: raise ValueError
    except Exception:
        return await m.answer("❌ Kanal topilmadi, ochiq (@username li) emas yoki bot kanalda admin emas. To'g'rilab qayta yuboring yoki /cancel.")
    run("REPLACE INTO channels VALUES(?,?,?)", str(chat.id), chat.title, f"https://t.me/{chat.username}"); await state.clear()
    await m.answer(f"✅ Qo'shildi: {esc(chat.title)}", reply_markup=kbd([B("🔒 Majburiy obuna", "subs")]))

@dp.callback_query(F.data.startswith("sdel:"), ADM)
async def sdel(c: CallbackQuery):
    run("DELETE FROM channels WHERE chat=?", c.data[5:]); await subs(c)


# ---------- Mijoz: lokatsiya va chek (state'li handlerlardan KEYIN turishi shart) ----------
@dp.message(F.location)
async def got_location(m: Message):
    o = q1("SELECT * FROM orders WHERE tg_id=? AND status='awaiting_location' ORDER BY id DESC", m.from_user.id)
    if not o: return await m.answer("Hozircha lokatsiya kutayotgan buyurtma yo'q.", reply_markup=ReplyKeyboardRemove())
    run("UPDATE orders SET lat=?, lon=? WHERE id=?", m.location.latitude, m.location.longitude, o["id"])
    await m.answer("📍 Lokatsiya qabul qilindi.", reply_markup=ReplyKeyboardRemove())
    if o["pay"] == "balance":
        run("UPDATE orders SET status='new' WHERE id=?", o["id"])
        await m.answer(f"✅ Buyurtma #{o['id']} qabul qilindi (balansdan to'landi).")
        await notify_order(o["id"])
    else:
        run("UPDATE orders SET status='awaiting_payment' WHERE id=?", o["id"])
        if not await ask_payment(m.from_user.id, o["total"], f"🛒 Buyurtma #{o['id']}", "order", o["id"]):
            await m.answer(f"To'lov rekvizitlari hali kiritilmagan. Iltimos @{ORDER_USERNAME} ga murojaat qiling.")

@dp.message(F.photo)
async def got_check(m: Message):
    if m.from_user.id in ADMINS: return
    p = q1("SELECT * FROM payments WHERE tg_id=? AND status='awaiting' ORDER BY id DESC", m.from_user.id)
    if not p: return await m.answer("Hozircha to'lov kutayotgan buyurtma yo'q.")
    fid = m.photo[-1].file_id
    run("UPDATE payments SET status='checking', file_id=? WHERE id=?", fid, p["id"])
    what = f"Buyurtma #{p['ref']}" if p["kind"] == "order" else "Balansni to'ldirish"
    cap = (f"💳 <b>To'lov cheki #{p['id']}</b>\n👤 {who(m.from_user.id)}\n📌 {what}\n💰 Kutilgan summa: <b>{fmt(p['amount'])}</b>\n\n"
           f"<b>To'lovni tasdiqlaysizmi?</b>")
    k = kbd([B("✅ Bajarildi", f"pay:ok:{p['id']}"), B("❌ Bajarilmadi", f"pay:no:{p['id']}")], [B("🗑 Bekor qilish", f"pay:cx:{p['id']}")])
    for a in ADMINS:
        try: await bot.send_photo(a, fid, caption=cap, reply_markup=k)
        except Exception: pass
    await m.answer("✅ Chek qabul qilindi. Admin tekshirmoqda, biroz kuting ⏳")


# ---------- Mini ilova API ----------
def check_init(init):
    try:
        data = dict(parse_qsl(init, keep_blank_values=True)); h = data.pop("hash", "")
        s = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(hmac.new(secret, s.encode(), hashlib.sha256).hexdigest(), h): return None
        return json.loads(data["user"])
    except Exception: return None

def err(msg, code=400): return web.json_response({"error": msg}, status=code)
def ok(**kw): return web.json_response({"ok": True, **kw})

async def deny(u):
    r = q1("SELECT blocked FROM tg_users WHERE tg_id=?", u["id"])
    if r and r["blocked"]: return err("Siz bloklangansiz", 403)
    if u["id"] not in ADMINS and await unsubscribed(u["id"]): return err("Avval kanallarga obuna bo'ling", 403)

async def api_products(request):
    rt = {r["pid"]: (r["a"], r["n"]) for r in db.execute("SELECT pid, AVG(rating) a, COUNT(*) n FROM reviews GROUP BY pid")}
    out = []
    for p in db.execute("SELECT * FROM products ORDER BY id DESC"):
        vs = []
        for v in db.execute("SELECT * FROM variants WHERE product_id=?", (p["id"],)):
            ph = [x["file_id"] for x in db.execute("SELECT file_id FROM photos WHERE variant_id=? ORDER BY id", (v["id"],))] or [v["file_id"]]
            vs.append({"id": v["id"], "color": v["color"], "price": v["price"], "img": f"/img/{ph[0]}", "imgs": [f"/img/{x}" for x in ph]})
        if vs:
            a, n = rt.get(p["id"], (0, 0))
            out.append({"id": p["id"], "name": p["name"], "type": p["type"], "rating": round(a, 1) if n else 0, "rcount": n, "variants": vs})
    return web.json_response({"order_username": ORDER_USERNAME, "products": out})

async def api_reviews(request):
    rows = db.execute("SELECT * FROM reviews WHERE pid=? ORDER BY id DESC LIMIT 30", (int(request.match_info["pid"]),)).fetchall()
    return web.json_response({"reviews": [{"name": r["name"], "rating": r["rating"], "text": r["text"] or "",
        "img": f"/img/{r['file_id']}" if r["file_id"] else "", "date": time.strftime("%d.%m.%Y", time.localtime(r["created"]))} for r in rows]})

async def api_review(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    d = await deny(u)
    if d: return d
    try: oid, pid, rating = int(b["order_id"]), int(b["pid"]), int(b["rating"])
    except Exception: return err("Ma'lumot noto'g'ri")
    o = q1("SELECT * FROM orders WHERE id=? AND tg_id=? AND status='done'", oid, u["id"])
    prod = q1("SELECT * FROM products WHERE id=?", pid)
    if not o or not prod or not 1 <= rating <= 5: return err("Baholash mumkin emas")
    its = json.loads(o["items"])
    if pid not in [i.get("pid") for i in its] and prod["name"] not in [i["name"] for i in its]: return err("Bu tovar buyurtmada yo'q")
    if q1("SELECT 1 FROM reviews WHERE order_id=? AND pid=?", oid, pid): return err("Siz bu tovarni allaqachon baholagansiz")
    text = (b.get("text") or "").strip()[:500]
    usr = q1("SELECT name FROM users WHERE tg_id=?", u["id"])
    name = ((usr["name"] if usr else u.get("first_name", "Mijoz")) or "Mijoz").split()[0]
    raw = None
    if b.get("photo"):
        try: raw = base64.b64decode(b["photo"].split(",", 1)[-1])
        except Exception: return err("Rasm noto'g'ri")
        if len(raw) > 4_000_000: return err("Rasm juda katta")
    rid = run("INSERT INTO reviews(pid,order_id,tg_id,name,rating,text,created) VALUES(?,?,?,?,?,?,?)", pid, oid, u["id"], name, rating, text, time.time()).lastrowid
    cap = (f"⭐ <b>Yangi sharh #{rid}</b>\n👤 {who(u['id'])}\n🛍 {esc(prod['name'])}\n{'★' * rating}{'☆' * (5 - rating)} {rating}/5"
           + (f"\n\n{esc(text)}" if text else ""))
    k = kbd([B("🗑 O'chirish", f"rvdel:{rid}")]); fid = None
    try:
        if raw:
            msg = await bot.send_photo(ADMIN_LIST[0], BufferedInputFile(raw, "review.jpg"), caption=cap, reply_markup=k)
            fid = msg.photo[-1].file_id; run("UPDATE reviews SET file_id=? WHERE id=?", fid, rid)
        else: await bot.send_message(ADMIN_LIST[0], cap, reply_markup=k)
    except Exception:
        run("DELETE FROM reviews WHERE id=?", rid); return err("Yuborib bo'lmadi, qayta urinib ko'ring")
    for a in ADMIN_LIST[1:]:
        try:
            if fid: await bot.send_photo(a, fid, caption=cap, reply_markup=k)
            else: await bot.send_message(a, cap, reply_markup=k)
        except Exception: pass
    return ok()

async def api_me(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    await touch(u["id"], (f"{u.get('first_name', '')} {u.get('last_name', '')}").strip() or "Foydalanuvchi", u.get("username"))
    t = q1("SELECT * FROM tg_users WHERE tg_id=?", u["id"]); r = q1("SELECT * FROM users WHERE tg_id=?", u["id"])
    miss = [] if u["id"] in ADMINS else await unsubscribed(u["id"])
    ref = ref_stats(u["id"]); ref["link"] = f"https://t.me/{await botname()}?start=ref_{u['id']}"
    return ok(user=dict(r) if r else None, balance=t["balance"], blocked=bool(t["blocked"]), ref=ref,
              likes=[x["pid"] for x in db.execute("SELECT pid FROM likes WHERE tg_id=?", (u["id"],))],
              unsub=[{"title": c["title"], "link": c["link"]} for c in miss])

async def api_reg_send(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    d = await deny(u)
    if d: return d
    phone = re.sub(r"[^\d+]", "", b.get("phone", ""))
    if len(re.sub(r"\D", "", phone)) < 9: return err("Telefon raqam noto'g'ri")
    row = q1("SELECT ts FROM codes WHERE tg_id=?", u["id"])
    if row and time.time() - row["ts"] < 60: return err("Kod yaqinda yuborilgan. 1 daqiqa kuting.")
    code = f"{secrets.randbelow(100000):05d}"
    try: await bot.send_message(u["id"], f"🔐 Tasdiqlash kodi: <b>{code}</b>\nKodni hech kimga bermang.")
    except Exception: return err("Botda /start bosing va qayta urinib ko'ring.")
    run("REPLACE INTO codes VALUES(?,?,?,?,0)", u["id"], phone, code, time.time())
    return ok()

async def api_reg_verify(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    r = q1("SELECT * FROM codes WHERE tg_id=?", u["id"]); name = (b.get("name") or "").strip()[:40]
    if not r or time.time() - r["ts"] > 600 or r["tries"] >= 5: return err("Kod eskirgan. Qaytadan kod oling.")
    run("UPDATE codes SET tries=tries+1 WHERE tg_id=?", u["id"])
    if not hmac.compare_digest(r["code"], str(b.get("code", ""))): return err("Kod noto'g'ri")
    if not name: return err("Ismingizni kiriting")
    nn = re.sub(r"\D", "", r["phone"])[-9:]
    for o in db.execute("SELECT phone FROM users WHERE tg_id!=?", (u["id"],)).fetchall():
        if re.sub(r"\D", "", o["phone"] or "")[-9:] == nn: return err("Bu telefon raqam boshqa akkauntga ulangan")
    run("REPLACE INTO users VALUES(?,?,?,?)", u["id"], r["phone"], name, u.get("username"))
    run("DELETE FROM codes WHERE tg_id=?", u["id"])
    return ok(user=dict(q1("SELECT * FROM users WHERE tg_id=?", u["id"])))

async def api_promo(request):
    b = await request.json()
    u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    r = q1("SELECT * FROM promos WHERE code=?", re.sub(r"\s", "", b.get("code", "")).upper())
    e = promo_check(r, u["id"])
    return err(e, 404) if e else ok(code=r["code"], percent=r["percent"])

async def api_order(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    d = await deny(u)
    if d: return d
    if not q1("SELECT 1 FROM users WHERE tg_id=?", u["id"]): return err("Avval ro'yxatdan o'ting", 403)
    items, sub = [], 0
    for it in b.get("items", []):
        v = q1("SELECT v.*, p.name FROM variants v JOIN products p ON p.id=v.product_id WHERE v.id=?", int(it["vid"]))
        if not v: continue
        q = max(1, min(int(it["qty"]), 99)); sub += v["price"] * q
        items.append({"name": v["name"], "color": v["color"], "price": v["price"], "qty": q, "pid": v["product_id"]})
    if not items: return err("Savat bo'sh")
    for old in db.execute("SELECT id FROM orders WHERE tg_id=? AND status IN ('awaiting_location','awaiting_payment')", (u["id"],)).fetchall():
        cancel_order(old["id"])
    code = re.sub(r"\s", "", b.get("promo") or "").upper(); pr = q1("SELECT * FROM promos WHERE code=?", code) if code else None
    if code:
        e = promo_check(pr, u["id"])
        if e: return err(e)
    disc = sub * pr["percent"] // 100 if pr else 0; total = sub - disc
    pay = "balance" if b.get("pay") == "balance" else "card"
    if pay == "balance":
        if db.execute("UPDATE tg_users SET balance=balance-? WHERE tg_id=? AND balance>=?", (total, u["id"], total)).rowcount == 0:
            db.commit(); return err("Balansingiz yetarli emas")
    cur = run("INSERT INTO orders(tg_id,items,subtotal,discount,total,promo,status,created,pay,paid) VALUES(?,?,?,?,?,?,?,?,?,?)",
              u["id"], json.dumps(items, ensure_ascii=False), sub, disc, total, pr["code"] if pr else None, "awaiting_location", time.time(), pay, 1 if pay == "balance" else 0)
    if pr and pr["uses_left"] is not None: run("UPDATE promos SET uses_left=uses_left-1 WHERE code=?", pr["code"])
    kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📍 Lokatsiyamni yuborish", request_location=True)]], resize_keyboard=True, one_time_keyboard=True)
    await bot.send_message(u["id"], f"🛒 Buyurtma #{cur.lastrowid} — {fmt(total)}\nYetkazib berish uchun pastdagi tugma orqali <b>aniq lokatsiyangizni</b> yuboring 👇", reply_markup=kb)
    return ok(id=cur.lastrowid)

async def api_topup(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    d = await deny(u)
    if d: return d
    amt = digits(b.get("amount"))
    if amt < 1000: return err("Kamida 1 000 so'm kiriting")
    if not await ask_payment(u["id"], amt, "💰 Balansni to'ldirish", "topup", 0): return err("To'lov rekvizitlari hali kiritilmagan. Admin bilan bog'laning.")
    return ok()

async def api_orders(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    out = []
    for r in db.execute("SELECT * FROM orders WHERE tg_id=? ORDER BY id DESC LIMIT 30", (u["id"],)).fetchall():
        done = {x["pid"] for x in db.execute("SELECT pid FROM reviews WHERE order_id=?", (r["id"],))}
        items = json.loads(r["items"])
        for it in items:
            pid = it.get("pid")
            if not pid:
                pr = q1("SELECT id FROM products WHERE name=?", it["name"]); pid = pr["id"] if pr else None
            vv = q1("SELECT file_id FROM variants WHERE product_id=? ORDER BY id", pid) if pid else None
            it["pid"] = pid; it["reviewed"] = pid in done; it["img"] = f"/img/{vv['file_id']}" if vv else ""
        out.append({"id": r["id"], "status": r["status"], "status_text": STATUS[r["status"]], "total": r["total"], "items": items, "created": r["created"]})
    return ok(orders=out)

async def api_help(request):
    b = await request.json(); u = check_init(b.get("initData", "")); text = (b.get("text") or "").strip()[:1000]
    if not u or not text: return err("Xabar yozing")
    d = await deny(u)
    if d: return d
    cur = run("INSERT INTO help(tg_id,text,created) VALUES(?,?,?)", u["id"], text, time.time())
    usr = q1("SELECT * FROM users WHERE tg_id=?", u["id"])
    who_ = (mention(usr) + f"\n📞 {esc(usr['phone'])}") if usr else who(u["id"])
    for a in ADMINS:
        try: await bot.send_message(a, f"🆘 <b>Yordam so'rovi</b>\n👤 {who_}\n\n{esc(text)}", reply_markup=kbd([B("💬 Javob berish", f"hr:{cur.lastrowid}")]))
        except Exception: pass
    return ok()

async def api_like(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    try: pid = int(b["pid"])
    except Exception: return err("Ma'lumot noto'g'ri")
    if b.get("on"):
        if not q1("SELECT 1 FROM products WHERE id=?", pid): return err("Tovar topilmadi")
        run("INSERT OR IGNORE INTO likes(tg_id,pid,created) VALUES(?,?,?)", u["id"], pid, time.time())
    else: run("DELETE FROM likes WHERE tg_id=? AND pid=?", u["id"], pid)
    return ok()

async def api_img(request):
    fid = request.match_info["fid"]; path = os.path.join("cache", re.sub(r"[^\w-]", "_", fid))
    if not os.path.exists(path):
        buf = io.BytesIO(); await bot.download(fid, destination=buf)
        with open(path, "wb") as f: f.write(buf.getvalue())
    return web.FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})

async def index(request): return web.FileResponse("webapp/index.html")

async def do_backup():
    try:
        m = os.path.getmtime(DB_PATH)
        if m <= BK["m"]: return
        tmp = "backup_tmp.db"; dst = sqlite3.connect(tmp); db.backup(dst); dst.close()
        msg = await bot.send_document(BACKUP_CHAT, FSInputFile(tmp, filename="shop_backup.db"),
                                      caption="🗄 Baza zaxirasi. O'chirmang va pinni olib tashlamang.", disable_notification=True)
        await bot.pin_chat_message(BACKUP_CHAT, msg.message_id, disable_notification=True)
        old = BK["msg"]; BK["msg"], BK["m"] = msg.message_id, m
        if old:
            try: await bot.delete_message(BACKUP_CHAT, old)
            except Exception: pass
    except Exception as e: print("Zaxira xatosi:", e)

async def backup_loop():
    while True:
        await asyncio.sleep(BACKUP_EVERY); await do_backup()

@dp.message(Command("backup"), ADM)
async def backup_cmd(m: Message):
    BK["m"] = 0; await do_backup(); await m.answer("Zaxira yuborildi ✅")


async def health(request): return web.Response(text="ok")

async def keep_alive():
    """Har 5 daqiqada o'z manziliga kirib, Render servisni uxlatib qo'ymasligi uchun."""
    import aiohttp
    url = WEBAPP_URL.rstrip("/") + "/health"
    while True:
        await asyncio.sleep(300)
        try:
            async with aiohttp.ClientSession() as ses: await ses.get(url, timeout=aiohttp.ClientTimeout(total=20))
        except Exception: pass


async def main():
    app = web.Application(client_max_size=8 * 1024 * 1024)
    app.add_routes([web.get("/", index), web.get("/health", health), web.get("/api/products", api_products), web.get("/img/{fid}", api_img),
                    web.post("/api/me", api_me), web.post("/api/reg/send", api_reg_send), web.post("/api/reg/verify", api_reg_verify),
                    web.post("/api/promo", api_promo), web.post("/api/order", api_order), web.post("/api/orders", api_orders),
                    web.post("/api/topup", api_topup), web.post("/api/help", api_help), web.post("/api/review", api_review), web.post("/api/like", api_like),
                    web.get(r"/api/reviews/{pid:\d+}", api_reviews)])
    runner = web.AppRunner(app); await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    task = asyncio.create_task(backup_loop()); ka = asyncio.create_task(keep_alive())
    try: await dp.start_polling(bot)
    finally:
        task.cancel(); ka.cancel(); await do_backup()

asyncio.run(main())
