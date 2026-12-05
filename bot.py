import os, re, io, json, hmac, hashlib, time, secrets, asyncio, sqlite3
from urllib.parse import parse_qsl
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
                           WebAppInfo, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove)

TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(x) for x in os.environ["ADMIN_IDS"].split(",")}
WEBAPP_URL = os.environ["WEBAPP_URL"]
ORDER_USERNAME = os.environ.get("ORDER_USERNAME", "uzmnv").lstrip("@")
PORT = int(os.environ.get("PORT", 8080))

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
db = sqlite3.connect("shop.db", check_same_thread=False)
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
""")
os.makedirs("cache", exist_ok=True)

STATUS = {"awaiting_location": "📍 Lokatsiya kutilmoqda", "new": "🕐 Qabul qilindi",
          "collecting": "📦 Buyurtma yig'ilyapti", "delivering": "🚚 Yetkazib berilyapti",
          "ready": "✅ Buyurtmani olishingiz mumkin", "cancelled": "❌ Bekor qilindi"}


def fmt(n): return f"{int(n):,}".replace(",", " ") + " so'm"
def esc(s): return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
def mention(u): return f'<a href="tg://user?id={u["tg_id"]}">{esc(u["name"])}</a>' + (f' (@{u["username"]})' if u["username"] else "")


class Add(StatesGroup): name = State(); type = State(); color = State(); photo = State(); price = State()
class PromoAdd(StatesGroup): code = State(); percent = State()
class Reply(StatesGroup): text = State()


def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Tovar qo'shish", callback_data="add")],
        [InlineKeyboardButton(text="📋 Tovarlar / o'chirish", callback_data="list")],
        [InlineKeyboardButton(text="🎟 Promo kod yaratish", callback_data="promo_add")],
        [InlineKeyboardButton(text="🎟 Promo kodlar", callback_data="promo_list")]])


@dp.message(CommandStart())
async def start(m: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🛍 Do'konni ochish", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await m.answer("Aksesuarlar do'koniga xush kelibsiz! 👇", reply_markup=kb)


@dp.message(Command("admin"))
async def admin(m: Message):
    if m.from_user.id in ADMINS: await m.answer("Admin panel:", reply_markup=admin_kb())


# ---------- Admin: tovar qo'shish ----------
@dp.callback_query(F.data == "add")
async def add_start(c: CallbackQuery, state: FSMContext):
    if c.from_user.id not in ADMINS: return
    await state.set_state(Add.name); await c.message.answer("1️⃣ Tovar nomini yozing:"); await c.answer()

@dp.message(Add.name)
async def p_name(m: Message, state: FSMContext):
    await state.update_data(name=m.text); await state.set_state(Add.type)
    await m.answer("2️⃣ Tovar turini yozing (Soat, Kamar, Hamyon...):")

@dp.message(Add.type)
async def p_type(m: Message, state: FSMContext):
    d = await state.get_data()
    cur = db.execute("INSERT INTO products(name,type) VALUES(?,?)", (d["name"], m.text)); db.commit()
    await state.update_data(pid=cur.lastrowid); await state.set_state(Add.color)
    await m.answer("3️⃣ Variant rangini yozing:")

@dp.message(Add.color)
async def v_color(m: Message, state: FSMContext):
    await state.update_data(color=m.text); await state.set_state(Add.photo); await m.answer("4️⃣ Variant rasmini yuboring:")

@dp.message(Add.photo, F.photo)
async def v_photo(m: Message, state: FSMContext):
    await state.update_data(file_id=m.photo[-1].file_id); await state.set_state(Add.price)
    await m.answer("5️⃣ Narxini yozing (faqat raqam, masalan: 85000):")

@dp.message(Add.price)
async def v_price(m: Message, state: FSMContext):
    digits = re.sub(r"\D", "", m.text or "")
    if not digits: return await m.answer("Faqat raqam yozing, masalan: 85000")
    d = await state.get_data()
    db.execute("INSERT INTO variants(product_id,color,price,file_id) VALUES(?,?,?,?)", (d["pid"], d["color"], int(digits), d["file_id"])); db.commit()
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="➕ Yana variant", callback_data="more")],
                                               [InlineKeyboardButton(text="✅ Tayyor", callback_data="done")]])
    await m.answer("Variant saqlandi ✅", reply_markup=kb)

@dp.callback_query(F.data == "more")
async def more(c: CallbackQuery, state: FSMContext):
    await state.set_state(Add.color); await c.message.answer("Yangi variant rangini yozing:"); await c.answer()

@dp.callback_query(F.data == "done")
async def done(c: CallbackQuery, state: FSMContext):
    await state.clear(); await c.message.answer("Tovar mini ilovaga qo'shildi 🎉", reply_markup=admin_kb()); await c.answer()

@dp.callback_query(F.data == "list")
async def list_products(c: CallbackQuery):
    if c.from_user.id not in ADMINS: return
    rows = db.execute("SELECT * FROM products").fetchall()
    if not rows: await c.message.answer("Hozircha tovar yo'q.")
    for r in rows:
        n = db.execute("SELECT COUNT(*) FROM variants WHERE product_id=?", (r["id"],)).fetchone()[0]
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🗑 O'chirish", callback_data=f"del:{r['id']}")]])
        await c.message.answer(f"{esc(r['name'])} ({esc(r['type'])}) — {n} variant", reply_markup=kb)
    await c.answer()

@dp.callback_query(F.data.startswith("del:"))
async def delete(c: CallbackQuery):
    if c.from_user.id not in ADMINS: return
    pid = int(c.data.split(":")[1])
    db.execute("DELETE FROM variants WHERE product_id=?", (pid,)); db.execute("DELETE FROM products WHERE id=?", (pid,)); db.commit()
    await c.message.edit_text("O'chirildi 🗑"); await c.answer()


# ---------- Admin: promo kodlar ----------
@dp.callback_query(F.data == "promo_add")
async def promo_add(c: CallbackQuery, state: FSMContext):
    if c.from_user.id not in ADMINS: return
    await state.set_state(PromoAdd.code); await c.message.answer("Promo kod matnini yozing (masalan: YANGI10):"); await c.answer()

@dp.message(PromoAdd.code)
async def promo_code(m: Message, state: FSMContext):
    code = re.sub(r"\s", "", (m.text or "")).upper()
    if not code: return await m.answer("Kodni yozing.")
    await state.update_data(code=code); await state.set_state(PromoAdd.percent)
    await m.answer("Necha foiz chegirma? (1–90):")

@dp.message(PromoAdd.percent)
async def promo_percent(m: Message, state: FSMContext):
    digits = re.sub(r"\D", "", m.text or "")
    if not digits or not 1 <= int(digits) <= 90: return await m.answer("1 dan 90 gacha son yozing.")
    d = await state.get_data()
    db.execute("REPLACE INTO promos VALUES(?,?)", (d["code"], int(digits))); db.commit(); await state.clear()
    await m.answer(f"Promo kod yaratildi: <b>{d['code']}</b> — {digits}% 🎟", reply_markup=admin_kb())

@dp.callback_query(F.data == "promo_list")
async def promo_list(c: CallbackQuery):
    if c.from_user.id not in ADMINS: return
    rows = db.execute("SELECT * FROM promos").fetchall()
    if not rows: await c.message.answer("Promo kod yo'q.")
    for r in rows:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🗑 O'chirish", callback_data=f"pdel:{r['code']}")]])
        await c.message.answer(f"<b>{esc(r['code'])}</b> — {r['percent']}%", reply_markup=kb)
    await c.answer()

@dp.callback_query(F.data.startswith("pdel:"))
async def promo_del(c: CallbackQuery):
    if c.from_user.id not in ADMINS: return
    db.execute("DELETE FROM promos WHERE code=?", (c.data.split(":", 1)[1],)); db.commit()
    await c.message.edit_text("O'chirildi 🗑"); await c.answer()


# ---------- Lokatsiya -> buyurtma adminga ----------
def order_text(o, u):
    items = "\n".join(f"• {esc(i['name'])} ({esc(i['color'])}) × {i['qty']} = {fmt(i['price'] * i['qty'])}" for i in json.loads(o["items"]))
    promo = f"\n🎟 Promo: {esc(o['promo'])} (−{fmt(o['discount'])})" if o["promo"] else ""
    return (f"🆕 <b>Buyurtma #{o['id']}</b>\n👤 {mention(u)}\n📞 {esc(u['phone'])}\n\n{items}{promo}\n\n💰 <b>Jami: {fmt(o['total'])}</b>")

def status_kb(oid):
    b = lambda t, s: InlineKeyboardButton(text=t, callback_data=f"st:{oid}:{s}")
    return InlineKeyboardMarkup(inline_keyboard=[[b("📦 Yig'ilyapti", "collecting"), b("🚚 Yetkazilyapti", "delivering")],
                                                 [b("✅ Olish mumkin", "ready"), b("❌ Bekor", "cancelled")]])

@dp.message(F.location)
async def got_location(m: Message):
    o = db.execute("SELECT * FROM orders WHERE tg_id=? AND status='awaiting_location' ORDER BY id DESC", (m.from_user.id,)).fetchone()
    if not o: return await m.answer("Hozircha lokatsiya kutayotgan buyurtma yo'q.", reply_markup=ReplyKeyboardRemove())
    db.execute("UPDATE orders SET lat=?, lon=?, status='new' WHERE id=?", (m.location.latitude, m.location.longitude, o["id"])); db.commit()
    o = db.execute("SELECT * FROM orders WHERE id=?", (o["id"],)).fetchone()
    u = db.execute("SELECT * FROM users WHERE tg_id=?", (m.from_user.id,)).fetchone()
    await m.answer(f"✅ Buyurtma #{o['id']} qabul qilindi! Holatini mini ilovadagi «Buyurtmalarim» bo'limida kuzating.", reply_markup=ReplyKeyboardRemove())
    for a in ADMINS:
        try:
            await bot.send_message(a, order_text(o, u), reply_markup=status_kb(o["id"]))
            await bot.send_location(a, o["lat"], o["lon"])
        except Exception: pass

@dp.callback_query(F.data.startswith("st:"))
async def set_status(c: CallbackQuery):
    if c.from_user.id not in ADMINS: return
    _, oid, st = c.data.split(":"); oid = int(oid)
    db.execute("UPDATE orders SET status=? WHERE id=?", (st, oid)); db.commit()
    o = db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    try: await bot.send_message(o["tg_id"], f"Buyurtma #{oid}: <b>{STATUS[st]}</b>")
    except Exception: pass
    await c.answer(f"#{oid}: {STATUS[st]}", show_alert=False)


# ---------- Yordam: admin javobi ----------
@dp.callback_query(F.data.startswith("hr:"))
async def help_reply(c: CallbackQuery, state: FSMContext):
    if c.from_user.id not in ADMINS: return
    await state.set_state(Reply.text); await state.update_data(hid=int(c.data[3:]))
    await c.message.answer("Javobingizni yozing:"); await c.answer()

@dp.message(Reply.text)
async def help_send(m: Message, state: FSMContext):
    h = db.execute("SELECT * FROM help WHERE id=?", (( await state.get_data())["hid"],)).fetchone(); await state.clear()
    try: await bot.send_message(h["tg_id"], f"💬 <b>Admin javobi:</b>\n{esc(m.text)}"); await m.answer("Yuborildi ✅")
    except Exception: await m.answer("Yuborib bo'lmadi.")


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

async def api_products(request):
    out = []
    for p in db.execute("SELECT * FROM products ORDER BY id DESC"):
        vs = [{"id": v["id"], "color": v["color"], "price": v["price"], "img": f"/img/{v['file_id']}"}
              for v in db.execute("SELECT * FROM variants WHERE product_id=?", (p["id"],))]
        if vs: out.append({"id": p["id"], "name": p["name"], "type": p["type"], "variants": vs})
    return web.json_response({"order_username": ORDER_USERNAME, "products": out})

async def api_me(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    r = db.execute("SELECT * FROM users WHERE tg_id=?", (u["id"],)).fetchone()
    return ok(user=dict(r) if r else None)

async def api_reg_send(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    phone = re.sub(r"[^\d+]", "", b.get("phone", ""))
    if len(re.sub(r"\D", "", phone)) < 9: return err("Telefon raqam noto'g'ri")
    row = db.execute("SELECT ts FROM codes WHERE tg_id=?", (u["id"],)).fetchone()
    if row and time.time() - row["ts"] < 60: return err("Kod yaqinda yuborilgan. 1 daqiqa kuting.")
    code = f"{secrets.randbelow(100000):05d}"
    try: await bot.send_message(u["id"], f"🔐 Tasdiqlash kodi: <b>{code}</b>\nKodni hech kimga bermang.")
    except Exception: return err("Botda /start bosing va qayta urinib ko'ring.")
    db.execute("REPLACE INTO codes VALUES(?,?,?,?,0)", (u["id"], phone, code, time.time())); db.commit()
    return ok()

async def api_reg_verify(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    r = db.execute("SELECT * FROM codes WHERE tg_id=?", (u["id"],)).fetchone()
    name = (b.get("name") or "").strip()[:40]
    if not r or time.time() - r["ts"] > 600 or r["tries"] >= 5: return err("Kod eskirgan. Qaytadan kod oling.")
    db.execute("UPDATE codes SET tries=tries+1 WHERE tg_id=?", (u["id"],)); db.commit()
    if not hmac.compare_digest(r["code"], str(b.get("code", ""))): return err("Kod noto'g'ri")
    if not name: return err("Ismingizni kiriting")
    db.execute("REPLACE INTO users VALUES(?,?,?,?)", (u["id"], r["phone"], name, u.get("username")))
    db.execute("DELETE FROM codes WHERE tg_id=?", (u["id"],)); db.commit()
    return ok(user=dict(db.execute("SELECT * FROM users WHERE tg_id=?", (u["id"],)).fetchone()))

async def api_promo(request):
    b = await request.json()
    r = db.execute("SELECT * FROM promos WHERE code=?", (re.sub(r"\s", "", b.get("code", "")).upper(),)).fetchone()
    return ok(code=r["code"], percent=r["percent"]) if r else err("Promo kod topilmadi", 404)

async def api_order(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    usr = db.execute("SELECT * FROM users WHERE tg_id=?", (u["id"],)).fetchone()
    if not usr: return err("Avval ro'yxatdan o'ting", 403)
    items, sub = [], 0
    for it in b.get("items", []):
        v = db.execute("SELECT v.*, p.name FROM variants v JOIN products p ON p.id=v.product_id WHERE v.id=?", (int(it["vid"]),)).fetchone()
        if not v: continue
        q = max(1, min(int(it["qty"]), 99)); sub += v["price"] * q
        items.append({"name": v["name"], "color": v["color"], "price": v["price"], "qty": q})
    if not items: return err("Savat bo'sh")
    pr = db.execute("SELECT * FROM promos WHERE code=?", (re.sub(r"\s", "", b.get("promo") or "").upper(),)).fetchone()
    disc = sub * pr["percent"] // 100 if pr else 0
    db.execute("UPDATE orders SET status='cancelled' WHERE tg_id=? AND status='awaiting_location'", (u["id"],))
    cur = db.execute("INSERT INTO orders(tg_id,items,subtotal,discount,total,promo,status,created) VALUES(?,?,?,?,?,?,?,?)",
                     (u["id"], json.dumps(items, ensure_ascii=False), sub, disc, sub - disc, pr["code"] if pr else None, "awaiting_location", time.time()))
    db.commit()
    kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📍 Lokatsiyamni yuborish", request_location=True)]], resize_keyboard=True, one_time_keyboard=True)
    await bot.send_message(u["id"], f"🛒 Buyurtma #{cur.lastrowid} — {fmt(sub - disc)}\nYetkazib berish uchun pastdagi tugma orqali <b>aniq lokatsiyangizni</b> yuboring 👇", reply_markup=kb)
    return ok(id=cur.lastrowid)

async def api_orders(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    if not u: return err("auth", 401)
    rows = db.execute("SELECT * FROM orders WHERE tg_id=? ORDER BY id DESC LIMIT 30", (u["id"],)).fetchall()
    return ok(orders=[{"id": r["id"], "status": r["status"], "status_text": STATUS[r["status"]], "total": r["total"],
                       "items": json.loads(r["items"]), "created": r["created"]} for r in rows])

async def api_help(request):
    b = await request.json(); u = check_init(b.get("initData", ""))
    text = (b.get("text") or "").strip()[:1000]
    if not u or not text: return err("Xabar yozing")
    cur = db.execute("INSERT INTO help(tg_id,text,created) VALUES(?,?,?)", (u["id"], text, time.time())); db.commit()
    usr = db.execute("SELECT * FROM users WHERE tg_id=?", (u["id"],)).fetchone()
    who = mention(usr) + f"\n📞 {esc(usr['phone'])}" if usr else f'<a href="tg://user?id={u["id"]}">{esc(u.get("first_name", "Foydalanuvchi"))}</a>' + (f' (@{u["username"]})' if u.get("username") else "")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💬 Javob berish", callback_data=f"hr:{cur.lastrowid}")]])
    for a in ADMINS:
        try: await bot.send_message(a, f"🆘 <b>Yordam so'rovi</b>\n👤 {who}\n\n{esc(text)}", reply_markup=kb)
        except Exception: pass
    return ok()

async def api_img(request):
    fid = request.match_info["fid"]; path = os.path.join("cache", re.sub(r"[^\w-]", "_", fid))
    if not os.path.exists(path):
        buf = io.BytesIO(); await bot.download(fid, destination=buf)
        with open(path, "wb") as f: f.write(buf.getvalue())
    return web.FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})

async def index(request): return web.FileResponse("webapp/index.html")

async def main():
    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/api/products", api_products), web.get("/img/{fid}", api_img),
                    web.post("/api/me", api_me), web.post("/api/reg/send", api_reg_send), web.post("/api/reg/verify", api_reg_verify),
                    web.post("/api/promo", api_promo), web.post("/api/order", api_order), web.post("/api/orders", api_orders),
                    web.post("/api/help", api_help)])
    runner = web.AppRunner(app); await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    await dp.start_polling(bot)

asyncio.run(main())
