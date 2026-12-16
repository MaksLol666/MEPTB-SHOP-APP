import asyncio, hashlib, hmac, json, os, sqlite3, time
from pathlib import Path
from urllib.parse import parse_qsl
from dotenv import load_dotenv
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
load_dotenv()
TOKEN=os.getenv("BOT_TOKEN",""); ADMIN=int(os.getenv("ADMIN_ID","0") or 0); URL=os.getenv("WEBAPP_URL",""); PORT=int(os.getenv("WEB_SERVER_PORT","8080"))
bot=Bot(TOKEN); dp=Dispatcher()
def db():
 c=sqlite3.connect("meptb_shop.db"); c.row_factory=sqlite3.Row; c.execute("PRAGMA foreign_keys=ON"); return c
def init():
 with db() as c:
  c.executescript("""
  CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT,name TEXT,banned INTEGER DEFAULT 0);
  CREATE TABLE IF NOT EXISTS catalogs(id INTEGER PRIMARY KEY AUTOINCREMENT,title TEXT UNIQUE,emoji TEXT);
  CREATE TABLE IF NOT EXISTS categories(id INTEGER PRIMARY KEY AUTOINCREMENT,catalog_id INTEGER,title TEXT,emoji TEXT,FOREIGN KEY(catalog_id) REFERENCES catalogs(id) ON DELETE CASCADE);
  CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY AUTOINCREMENT,category_id INTEGER,title TEXT,description TEXT,price REAL,stock INTEGER DEFAULT 0,image_url TEXT DEFAULT '',active INTEGER DEFAULT 1,FOREIGN KEY(category_id) REFERENCES categories(id) ON DELETE CASCADE);
  CREATE TABLE IF NOT EXISTS tickets(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,status TEXT DEFAULT 'open');
  CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
  """)
  c.execute("INSERT OR IGNORE INTO settings VALUES('fee',?)",(os.getenv("COMMISSION_USD","0.90"),)); c.execute("INSERT OR IGNORE INTO settings VALUES('rate',?)",(os.getenv("USD_RUB_RATE","84.45"),))
  if not c.execute("SELECT id FROM catalogs LIMIT 1").fetchone():
   c.execute("INSERT INTO catalogs(title,emoji) VALUES('Brawl Stars','🎮'),('OpenAI','🤖')")
def isadmin(uid): return bool(ADMIN and uid==ADMIN)
def touch(u):
 with db() as c: c.execute("INSERT INTO users VALUES(?,?,?,0) ON CONFLICT(id) DO UPDATE SET username=excluded.username,name=excluded.name",(u.id,u.username or "",u.full_name or ""))
def blocked(uid):
 with db() as c:
  r=c.execute("SELECT banned FROM users WHERE id=?",(uid,)).fetchone(); return bool(r and r[0])
def kb(uid):
 rows=[]
 if URL.startswith("https://") and "YOUR-DOMAIN" not in URL: rows.append([InlineKeyboardButton(text="✨ Открыть Mini App",web_app=WebAppInfo(url=URL))])
 rows += [[InlineKeyboardButton(text="🛍 Каталог",callback_data="catalogs")],[InlineKeyboardButton(text="🎧 Поддержка",callback_data="support")]]
 if isadmin(uid): rows.append([InlineKeyboardButton(text="⚙️ Админ-панель",callback_data="admin")])
 return InlineKeyboardMarkup(inline_keyboard=rows)
@dp.message(CommandStart())
async def start(m):
 touch(m.from_user)
 if blocked(m.from_user.id): return await m.answer("⛔ Доступ ограничен.")
 await m.answer("🖤 <b>MËPTB Shop</b>\nИгровые товары и цифровые услуги.",reply_markup=kb(m.from_user.id),parse_mode="HTML")
@dp.message(Command("id"))
async def ident(m): await m.answer(f"Твой ID: <code>{m.from_user.id}</code>",parse_mode="HTML")
@dp.callback_query(F.data=="home")
async def home(q): await q.message.edit_text("🖤 MËPTB Shop",reply_markup=kb(q.from_user.id)); await q.answer()
@dp.callback_query(F.data=="catalogs")
async def catalogs(q):
 with db() as c: rows=c.execute("SELECT * FROM catalogs ORDER BY id").fetchall()
 buttons=[[InlineKeyboardButton(text=f"{r['emoji']} {r['title']}",callback_data=f"cat:{r['id']}")] for r in rows]; buttons.append([InlineKeyboardButton(text="⬅️ Назад",callback_data="home")])
 await q.message.edit_text("🛍 Выбери каталог:",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)); await q.answer()
@dp.callback_query(F.data.startswith("cat:"))
async def cat(q):
 i=int(q.data.split(":")[1])
 with db() as c: r=c.execute("SELECT * FROM catalogs WHERE id=?",(i,)).fetchone(); rows=c.execute("SELECT * FROM categories WHERE catalog_id=?",(i,)).fetchall()
 if not r: return await q.answer("Не найдено",show_alert=True)
 b=[[InlineKeyboardButton(text=f"{x['emoji']} {x['title']}",callback_data=f"category:{x['id']}")] for x in rows]; b.append([InlineKeyboardButton(text="⬅️ Назад",callback_data="catalogs")])
 await q.message.edit_text(f"{r['emoji']} {r['title']} — категории:",reply_markup=InlineKeyboardMarkup(inline_keyboard=b)); await q.answer()
@dp.callback_query(F.data.startswith("category:"))
async def category(q):
 i=int(q.data.split(":")[1])
 with db() as c: r=c.execute("SELECT * FROM categories WHERE id=?",(i,)).fetchone(); rows=c.execute("SELECT * FROM products WHERE category_id=? AND active=1",(i,)).fetchall()
 if not r: return await q.answer("Не найдено",show_alert=True)
 text=f"{r['emoji']} <b>{r['title']}</b>\n"; buttons=[]
 for p in rows:
  stock="∞" if p["stock"]==0 else str(p["stock"]); text+=f"\n<b>{p['title']}</b>\n{p['description']}\n{p['price']:.2f} ₽ · Остаток: {stock}\n"
  buttons.append([InlineKeyboardButton(text=f"ℹ️ {p['title']}",callback_data=f"product:{p['id']}")])
 if not rows: text+="\nПока товаров нет."
 buttons.append([InlineKeyboardButton(text="⬅️ Назад",callback_data=f"cat:{r['catalog_id']}")])
 await q.message.edit_text(text,reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode="HTML"); await q.answer()
@dp.callback_query(F.data.startswith("product:"))
async def product(q):
 i=int(q.data.split(":")[1])
 with db() as c:
  p=c.execute("SELECT * FROM products WHERE id=? AND active=1",(i,)).fetchone(); fee=float(c.execute("SELECT value FROM settings WHERE key='fee'").fetchone()[0]); rate=float(c.execute("SELECT value FROM settings WHERE key='rate'").fetchone()[0])
 if not p: return await q.answer("Товар недоступен",show_alert=True)
 total=p["price"]+fee*rate; stock="∞" if p["stock"]==0 else str(p["stock"])
 text=f"🛒 <b>{p['title']}</b>\n{p['description']}\n\nТовар: {p['price']:.2f} ₽\nКомиссия: {fee:.2f} USD ({fee*rate:.2f} ₽)\n<b>Итого: {total:.2f} ₽</b>\nНаличие: {stock}"
 b=[[InlineKeyboardButton(text="🎧 Заказать / поддержка",callback_data="support")],[InlineKeyboardButton(text="⬅️ Назад",callback_data=f"category:{p['category_id']}")]]
 await q.message.edit_text(text,reply_markup=InlineKeyboardMarkup(inline_keyboard=b),parse_mode="HTML"); await q.answer()
@dp.callback_query(F.data=="support")
async def support(q):
 touch(q.from_user)
 with db() as c:
  r=c.execute("SELECT id FROM tickets WHERE user_id=? AND status='open' LIMIT 1",(q.from_user.id,)).fetchone(); tid=r[0] if r else c.execute("INSERT INTO tickets(user_id) VALUES(?)",(q.from_user.id,)).lastrowid
 await q.message.answer(f"🎧 Обращение #{tid} открыто. Напиши сообщение. Не отправляй пароли и одноразовые коды.")
 if ADMIN: await bot.send_message(ADMIN,f"Новое обращение #{tid}, пользователь {q.from_user.id}.")
 await q.answer()
@dp.message(Command("reply"))
async def reply(m):
 if not isadmin(m.from_user.id): return
 a=(m.text or "").split(maxsplit=2)
 if len(a)<3 or not a[1].isdigit(): return await m.answer("Формат: /reply USER_ID текст")
 await bot.send_message(int(a[1]),"💬 Ответ поддержки:\n"+a[2]); await m.answer("Отправлено.")
@dp.message(F.text & ~F.text.startswith("/"))
async def inbox(m):
 if not m.from_user or not m.text or m.text.startswith("/"): return
 touch(m.from_user)
 if blocked(m.from_user.id): return
 if not isadmin(m.from_user.id) and ADMIN:
  with db() as c: t=c.execute("SELECT id FROM tickets WHERE user_id=? AND status='open' LIMIT 1",(m.from_user.id,)).fetchone()
  if t: await bot.send_message(ADMIN,f"Обращение #{t[0]} от {m.from_user.id}:\n{m.text}\nОтвет: /reply {m.from_user.id} текст")
def args(m):
 a=(m.text or "").split(maxsplit=1); return [x.strip() for x in a[1].split("|")] if len(a)>1 else []
@dp.callback_query(F.data=="admin")
async def panel(q):
 if not isadmin(q.from_user.id): return await q.answer("Нет доступа",show_alert=True)
 await q.message.answer("⚙️ <b>Админ-команды</b>\n/addcatalog Название | эмодзи\n/addcategory ID_каталога | Название | эмодзи\n/addproduct ID_категории | Название | цена | остаток | описание\n/deleteproduct ID\n/ban USER_ID\n/unban USER_ID\n/setrate Курс\n/setcommission USD\n/reply USER_ID текст\nОстаток 0 = без ограничений.",parse_mode="HTML"); await q.answer()
@dp.message(Command("addcatalog"))
async def addcatalog(m):
 if not isadmin(m.from_user.id): return
 a=args(m)
 if not a: return await m.answer("Формат: /addcatalog Название | 🎮")
 try:
  with db() as c: c.execute("INSERT INTO catalogs(title,emoji) VALUES(?,?)",(a[0],a[1] if len(a)>1 else "🛍"))
  await m.answer("Каталог создан.")
 except sqlite3.IntegrityError: await m.answer("Такой каталог уже есть.")
@dp.message(Command("addcategory"))
async def addcategory(m):
 if not isadmin(m.from_user.id): return
 a=args(m)
 if len(a)<2 or not a[0].isdigit(): return await m.answer("Формат: /addcategory ID | Название | эмодзи")
 try:
  with db() as c: c.execute("INSERT INTO categories(catalog_id,title,emoji) VALUES(?,?,?)",(int(a[0]),a[1],a[2] if len(a)>2 else "📁"))
  await m.answer("Категория создана.")
 except sqlite3.IntegrityError: await m.answer("Проверь ID каталога.")
@dp.message(Command("addproduct"))
async def addproduct(m):
 if not isadmin(m.from_user.id): return
 a=args(m)
 if len(a)<5 or not a[0].isdigit(): return await m.answer("Формат: /addproduct ID_категории | Название | цена | остаток | описание")
 try:
  with db() as c: c.execute("INSERT INTO products(category_id,title,price,stock,description) VALUES(?,?,?,?,?)",(int(a[0]),a[1],float(a[2].replace(",",".")),int(a[3]),a[4]))
  await m.answer("Товар добавлен в общий каталог.")
 except (ValueError,sqlite3.IntegrityError): await m.answer("Проверь поля и ID категории.")
@dp.message(Command("deleteproduct"))
async def deleteproduct(m):
 if not isadmin(m.from_user.id): return
 a=(m.text or "").split()
 if len(a)!=2 or not a[1].isdigit(): return await m.answer("Формат: /deleteproduct ID")
 with db() as c: c.execute("UPDATE products SET active=0 WHERE id=?",(int(a[1]),))
 await m.answer("Товар скрыт.")
@dp.message(Command("ban"))
async def ban(m):
 if not isadmin(m.from_user.id): return
 a=(m.text or "").split()
 if len(a)!=2 or not a[1].isdigit(): return await m.answer("Формат: /ban USER_ID")
 with db() as c: c.execute("INSERT INTO users(id,banned) VALUES(?,1) ON CONFLICT(id) DO UPDATE SET banned=1",(int(a[1]),))
 await m.answer("Пользователь заблокирован.")
@dp.message(Command("unban"))
async def unban(m):
 if not isadmin(m.from_user.id): return
 a=(m.text or "").split()
 if len(a)!=2 or not a[1].isdigit(): return await m.answer("Формат: /unban USER_ID")
 with db() as c: c.execute("UPDATE users SET banned=0 WHERE id=?",(int(a[1]),))
 await m.answer("Пользователь разблокирован.")
@dp.message(Command("list"))
async def list_items(m):
 if not isadmin(m.from_user.id): return
 with db() as c:
  cats=c.execute("SELECT * FROM catalogs ORDER BY id").fetchall()
  lines=["📚 Каталоги и категории:"]
  for x in cats:
   lines.append(f"\nКаталог #{x['id']}: {x['title']}")
   for y in c.execute("SELECT * FROM categories WHERE catalog_id=? ORDER BY id",(x["id"],)).fetchall():
    lines.append(f"  Категория #{y['id']}: {y['title']}")
    for p in c.execute("SELECT id,title FROM products WHERE category_id=? ORDER BY id",(y["id"],)).fetchall():
     lines.append(f"    Товар #{p['id']}: {p['title']}")
 await m.answer("\n".join(lines))
@dp.message(Command("setrate"))
async def setrate(m):
 if not isadmin(m.from_user.id): return
 try: v=float((m.text or "").split()[1].replace(",",".")); assert v>0
 except Exception: return await m.answer("Формат: /setrate 84.45")
 with db() as c: c.execute("UPDATE settings SET value=? WHERE key='rate'",(str(v),))
 await m.answer(f"Курс установлен: {v:.4f} ₽ за USD.")
@dp.message(Command("setcommission"))
async def setfee(m):
 if not isadmin(m.from_user.id): return
 try: v=float((m.text or "").split()[1].replace(",",".")); assert v>=0
 except Exception: return await m.answer("Формат: /setcommission 0.90")
 with db() as c: c.execute("UPDATE settings SET value=? WHERE key='fee'",(str(v),))
 await m.answer(f"Комиссия установлена: {v:.2f} USD.")
def verify(raw):
 try:
  d=dict(parse_qsl(raw,keep_blank_values=True)); h=d.pop("hash"); stamp=int(d.get("auth_date","0"))
  if time.time()-stamp>86400: return None
  check="\n".join(f"{k}={v}" for k,v in sorted(d.items())); secret=hmac.new(b"WebAppData",TOKEN.encode(),hashlib.sha256).digest()
  return d if hmac.compare_digest(hmac.new(secret,check.encode(),hashlib.sha256).hexdigest(),h) else None
 except Exception: return None
async def api(req):
 d=verify(req.headers.get("X-Telegram-Init-Data",""))
 if not d: return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
 try: u=json.loads(d["user"]); uid=int(u["id"])
 except Exception: return web.json_response({"message":"Ошибка авторизации."},status=401)
 if blocked(uid): return web.json_response({"message":"Доступ ограничен."},status=403)
 with db() as c:
  c.execute("INSERT INTO users(id,username,name) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET username=excluded.username,name=excluded.name",(uid,u.get("username",""),u.get("first_name","")))
  out=[]
  for x in c.execute("SELECT * FROM catalogs ORDER BY id").fetchall():
   z={"id":x["id"],"title":x["title"],"emoji":x["emoji"],"categories":[]}
   for y in c.execute("SELECT * FROM categories WHERE catalog_id=?",(x["id"],)).fetchall():
    ps=[dict(p) for p in c.execute("SELECT id,title,description,price,stock,image_url FROM products WHERE category_id=? AND active=1",(y["id"],)).fetchall()]
    z["categories"].append({"id":y["id"],"title":y["title"],"emoji":y["emoji"],"products":ps})
   out.append(z)
  st={r["key"]:r["value"] for r in c.execute("SELECT * FROM settings").fetchall()}
 return web.json_response({"catalogs":out,"pricing":{"commission_usd":float(st["fee"]),"usd_rub_rate":float(st["rate"])}})
async def webserver():
 app=web.Application(); app.router.add_get("/api/catalog",api); app.router.add_get("/health",lambda r:web.json_response({"ok":True})); app.router.add_static("/",str(Path("webapp").resolve()),show_index=True)
 runner=web.AppRunner(app); await runner.setup(); await web.TCPSite(runner,"0.0.0.0",PORT).start(); return runner
async def main():
 if not TOKEN: raise RuntimeError("Укажи BOT_TOKEN в .env")
 init(); runner=await webserver()
 try: await dp.start_polling(bot)
 finally: await runner.cleanup(); await bot.session.close()
if __name__=="__main__": asyncio.run(main())
