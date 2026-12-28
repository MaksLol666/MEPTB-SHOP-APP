from contextlib import contextmanager
from decimal import Decimal, ROUND_HALF_UP
import re
import secrets
import asyncio, html, hashlib, hmac, json, os, sqlite3, time, math, logging, uuid, io, shutil, aiohttp, xml.etree.ElementTree as ET
from pathlib import Path
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from dotenv import load_dotenv
from aiohttp import web
from PIL import Image, ImageOps
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, MenuButtonWebApp

load_dotenv()
TOKEN=os.getenv("BOT_TOKEN","").strip()
ADMIN=int(os.getenv("ADMIN_ID","0") or 0)
URL=os.getenv("WEBAPP_URL","https://deadshop.bothost.tech/").strip() or "https://deadshop.bothost.tech/"
APP_VERSION="20261228-4"
WEBSITE_ORIGIN=os.getenv("WEBSITE_ORIGIN","https://meptb-shop.lucidash13.chatgpt.site").rstrip("/")
APP_URL=URL+("&" if "?" in URL else "?")+"v="+APP_VERSION
PORT=int(os.getenv("PORT") or os.getenv("WEB_SERVER_PORT") or "3000")
RATE_REFRESH_SECONDS=6*60*60
BASE_DIR=Path(__file__).resolve().parent
DATA_DIR=BASE_DIR/'data'
DB_PATH=DATA_DIR/'meptb_shop.db'
IMAGE_DIR=DATA_DIR/'product_images'
ASSET_DIR=DATA_DIR/'store_assets'
MAX_IMAGE_SIZE=15*1024*1024
MAX_IMAGE_OUTPUT=5*1024*1024
IMAGE_MAX_SIDE=1800
MAX_ORDER_QUANTITY=100000
MAX_CART_PRODUCTS=50

# SCI compatibility must be confirmed in the merchant account before enabling live charges.
DUCKGO_ENABLED=os.getenv("DUCKGO_ENABLED","0")=="1"
DUCKGO_MODE=os.getenv("DUCKGO_MODE","test").strip().lower()
DUCKGO_MERCHANT_ID=os.getenv("DUCKGO_MERCHANT_ID","").strip()
DUCKGO_SECRET_1=os.getenv("DUCKGO_SECRET_1","")
DUCKGO_SECRET_2=os.getenv("DUCKGO_SECRET_2","")
DUCKGO_PAYMENT_URL=os.getenv("DUCKGO_PAYMENT_URL","https://pay.fk.money/").strip()
DUCKGO_SBP_METHOD=os.getenv("DUCKGO_SBP_METHOD","42").strip()
DUCKGO_LABEL="СБП №1"

class CartChangedError(ValueError):
    """The displayed order no longer matches the current server cart."""

bot=Bot(TOKEN or '123456:placeholder-for-tests')
dp=Dispatcher()

@dp.callback_query.outer_middleware()
async def check_callback_access(handler,event,data):
    if blocked(event.from_user.id):
        clear_input(event.from_user.id)
        return await event.answer("Доступ ограничен.",show_alert=True)
    return await handler(event,data)


def compress_image(raw):
    """Normalize uploaded images to optimized WebP while preserving aspect ratio."""
    try:
        with Image.open(io.BytesIO(raw)) as source:
            source.seek(0)
            image=ImageOps.exif_transpose(source)
            if image.mode not in ("RGB","RGBA"):
                image=image.convert("RGBA" if "A" in image.getbands() else "RGB")
            image.thumbnail((IMAGE_MAX_SIDE,IMAGE_MAX_SIDE),Image.Resampling.LANCZOS)
            output=io.BytesIO()
            image.save(output,format="WEBP",quality=88,method=6)
            result=output.getvalue()
            if len(result)>MAX_IMAGE_OUTPUT:
                output=io.BytesIO()
                image.save(output,format="WEBP",quality=82,method=6)
                result=output.getvalue()
            return result
    except Exception as exc:
        raise ValueError("Не удалось обработать изображение. Попробуй JPG, PNG или WEBP.") from exc

@contextmanager
def db():
    DATA_DIR.mkdir(parents=True,exist_ok=True)
    legacy_db=BASE_DIR/'meptb_shop.db'
    if not DB_PATH.exists() and legacy_db.exists():
        shutil.copy2(legacy_db,DB_PATH)
        logging.info('Migrated existing SQLite database to %s',DB_PATH)
    c=sqlite3.connect(str(DB_PATH))
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    try:
        with c:
            yield c
    finally:
        c.close()

def money(value):
    return float(Decimal(str(value)).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP))

def commission_rub(fee,rate):
    return money(Decimal(str(fee))*Decimal(str(rate)))

def strict_int(value, label):
    if type(value) is int:return value
    if isinstance(value,str) and re.fullmatch(r"-?\d+",value.strip()):
        try:return int(value.strip())
        except ValueError:pass
    raise ValueError(f"{label}: нужно целое число.")

def product_policy(body, existing=None):
    minimum=strict_int(body.get("min_quantity",existing["min_quantity"] if existing else 1),"Минимум")
    maximum=strict_int(body.get("max_quantity",existing["max_quantity"] if existing else 99),"Максимум")
    commission=body.get("commission_enabled",existing["commission_enabled"] if existing else True)
    if type(commission) not in (int,bool) or commission not in (0,1):
        raise ValueError("Комиссия: выбери включена или выключена.")
    if not 1<=minimum<=MAX_ORDER_QUANTITY:
        raise ValueError(f"Минимум должен быть от 1 до {MAX_ORDER_QUANTITY}.")
    if maximum!=0 and not minimum<=maximum<=MAX_ORDER_QUANTITY:
        raise ValueError(f"Максимум должен быть не меньше минимума и не больше {MAX_ORDER_QUANTITY}; 0 — без ограничения.")
    return minimum,maximum,int(commission)

def quantity_limit(p):
    configured=p["max_quantity"] or MAX_ORDER_QUANTITY
    return min(MAX_ORDER_QUANTITY,configured,p["stock"] if p["stock"]>0 else MAX_ORDER_QUANTITY)

def validate_quantity(p,qty):
    if qty<p["min_quantity"]:
        raise ValueError(f"«{p['title']}»: минимум {p['min_quantity']} шт.")
    if p["max_quantity"] and qty>p["max_quantity"]:
        raise ValueError(f"«{p['title']}»: максимум {p['max_quantity']} шт.")
    if qty>MAX_ORDER_QUANTITY:
        raise ValueError(f"Максимум {MAX_ORDER_QUANTITY} единиц одного товара.")
    if p["stock"]!=0 and (p["stock"]<qty or p["stock"]<0):
        raise ValueError(f"Недостаточно остатка товара: {p['title']}.")

def cart_quantities(items):
    if not isinstance(items,list) or len(items)>MAX_CART_PRODUCTS:
        raise ValueError("Некорректная корзина.")
    amounts={}
    for item in items:
        if not isinstance(item,dict):raise ValueError("Некорректная корзина.")
        pid=strict_int(item.get("product_id",0),"Товар")
        qty=strict_int(item.get("quantity",0),"Количество")
        if pid<=0 or pid>2**63-1 or not 1<=qty<=MAX_ORDER_QUANTITY:
            raise ValueError("Проверь количество товаров.")
        amounts[pid]=amounts.get(pid,0)+qty
        if amounts[pid]>MAX_ORDER_QUANTITY:
            raise ValueError(f"Максимум {MAX_ORDER_QUANTITY} единиц одного товара.")
    return amounts

def current_commission(c):
    settings={x["key"]:x["value"] for x in c.execute("SELECT key,value FROM settings WHERE key IN ('fee','rate')")}
    return commission_rub(settings.get("fee","0.90"),settings.get("rate","0"))

def unit_price(p,global_fee):
    fee=global_fee if p["commission_enabled"] else 0
    return money(Decimal(str(p["price"]))+Decimal(str(fee)))

def line_price(p,qty,global_fee):
    return money(Decimal(str(unit_price(p,global_fee)))*qty)

def priced_product(p,global_fee):
    return dict(p,commission_rub=global_fee if p["commission_enabled"] else 0,unit_price=unit_price(p,global_fee))

def utc_sql(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

def archive_unavailable_products(c):
    c.execute("UPDATE products SET active=0 WHERE active=1 AND (expires_at IS NOT NULL AND expires_at<=CURRENT_TIMESTAMP)")

def product_available_clause():
    return "(start_at IS NULL OR start_at<=CURRENT_TIMESTAMP) AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP) AND (stock=0 OR stock>=min_quantity)"

async def product_expiry_worker():
    while True:
        try:
            with db() as c:archive_unavailable_products(c)
        except Exception:logging.exception("Timed product cleanup failed")
        await asyncio.sleep(30)

def init():
    IMAGE_DIR.mkdir(parents=True,exist_ok=True)
    ASSET_DIR.mkdir(parents=True,exist_ok=True)
    with db() as c:
        had_shared_cart=bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cart_items'").fetchone())
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT,name TEXT,banned INTEGER DEFAULT 0,created_at TEXT DEFAULT CURRENT_TIMESTAMP,leaderboard_public INTEGER NOT NULL DEFAULT 0 CHECK(leaderboard_public IN (0,1)));
        CREATE TABLE IF NOT EXISTS website_codes(code_hash TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS website_sessions(token_hash TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'new',total REAL NOT NULL,created_at TEXT DEFAULT CURRENT_TIMESTAMP,updated_at TEXT DEFAULT CURRENT_TIMESTAMP,admin_note TEXT DEFAULT '',email TEXT DEFAULT '',delivery_method TEXT NOT NULL DEFAULT 'email',recipient_username TEXT NOT NULL DEFAULT '',FOREIGN KEY(user_id) REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS order_items(id INTEGER PRIMARY KEY AUTOINCREMENT,order_id INTEGER NOT NULL,product_id INTEGER NOT NULL,title TEXT NOT NULL,unit_price REAL NOT NULL,quantity INTEGER NOT NULL,line_total REAL NOT NULL,FOREIGN KEY(order_id) REFERENCES orders(id));
        CREATE TABLE IF NOT EXISTS order_status_events(order_id INTEGER NOT NULL,status TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(order_id,status),FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS product_requests(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,description TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new','planned','closed')),created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,FOREIGN KEY(user_id) REFERENCES users(id));
        CREATE INDEX IF NOT EXISTS product_requests_user_idx ON product_requests(user_id,created_at);
        CREATE TABLE IF NOT EXISTS order_reviews(id INTEGER PRIMARY KEY AUTOINCREMENT,order_id INTEGER NOT NULL UNIQUE,user_id INTEGER NOT NULL,rating INTEGER NOT NULL,comment TEXT NOT NULL DEFAULT '',created_at TEXT DEFAULT CURRENT_TIMESTAMP,FOREIGN KEY(order_id) REFERENCES orders(id));
        CREATE TABLE IF NOT EXISTS balance_transactions(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,amount REAL NOT NULL,type TEXT NOT NULL,description TEXT NOT NULL,order_id INTEGER,created_at TEXT DEFAULT CURRENT_TIMESTAMP,FOREIGN KEY(user_id) REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS duckgo_payments(
            id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, merchant_id TEXT NOT NULL,
            amount_kopecks INTEGER NOT NULL CHECK(amount_kopecks BETWEEN 1000 AND 10000000),
            mode TEXT NOT NULL CHECK(mode IN ('test','live')),
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','paid','test_paid')),
            provider_id TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            paid_at TEXT, hidden_at TEXT, UNIQUE(merchant_id,provider_id)
        );
        CREATE INDEX IF NOT EXISTS duckgo_user_idx ON duckgo_payments(user_id,created_at);
        CREATE TABLE IF NOT EXISTS topup_requests(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,amount REAL NOT NULL,status TEXT NOT NULL DEFAULT 'pending',created_at TEXT DEFAULT CURRENT_TIMESTAMP,processed_at TEXT DEFAULT NULL,FOREIGN KEY(user_id) REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS polling_cart(user_id INTEGER NOT NULL,product_id INTEGER NOT NULL,quantity INTEGER NOT NULL DEFAULT 1,PRIMARY KEY(user_id,product_id),FOREIGN KEY(user_id) REFERENCES users(id),FOREIGN KEY(product_id) REFERENCES products(id));
        CREATE TABLE IF NOT EXISTS cart_items(user_id INTEGER NOT NULL,product_id INTEGER NOT NULL,quantity INTEGER NOT NULL DEFAULT 1 CHECK(quantity BETWEEN 1 AND 100000),updated_at TEXT DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(user_id,product_id),FOREIGN KEY(user_id) REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS favorites(user_id INTEGER NOT NULL,product_id INTEGER NOT NULL,created_at TEXT DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(user_id,product_id));
        CREATE TABLE IF NOT EXISTS referral_rewards(id INTEGER PRIMARY KEY AUTOINCREMENT,referrer_id INTEGER NOT NULL,invited_user_id INTEGER NOT NULL,order_id INTEGER NOT NULL UNIQUE,amount REAL NOT NULL,created_at TEXT DEFAULT CURRENT_TIMESTAMP,UNIQUE(invited_user_id));
        CREATE TABLE IF NOT EXISTS broadcasts(id INTEGER PRIMARY KEY AUTOINCREMENT,admin_id INTEGER NOT NULL,message TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'queued',total INTEGER NOT NULL DEFAULT 0,sent INTEGER NOT NULL DEFAULT 0,failed INTEGER NOT NULL DEFAULT 0,created_at TEXT DEFAULT CURRENT_TIMESTAMP,finished_at TEXT,photo_url TEXT DEFAULT '',button_text TEXT DEFAULT '',button_url TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS broadcast_logs(id INTEGER PRIMARY KEY AUTOINCREMENT,broadcast_id INTEGER NOT NULL,user_id INTEGER NOT NULL,status TEXT NOT NULL,error TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,UNIQUE(broadcast_id,user_id));

        CREATE TABLE IF NOT EXISTS catalogs(id INTEGER PRIMARY KEY AUTOINCREMENT,title TEXT UNIQUE,emoji TEXT);
        CREATE TABLE IF NOT EXISTS categories(id INTEGER PRIMARY KEY AUTOINCREMENT,catalog_id INTEGER,title TEXT,emoji TEXT,FOREIGN KEY(catalog_id) REFERENCES catalogs(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY AUTOINCREMENT,category_id INTEGER,title TEXT,description TEXT,price REAL,stock INTEGER DEFAULT 0,image_url TEXT DEFAULT '',active INTEGER DEFAULT 1,start_at TEXT DEFAULT NULL,duration_seconds INTEGER DEFAULT 0,expires_at TEXT DEFAULT NULL,min_quantity INTEGER NOT NULL DEFAULT 1,max_quantity INTEGER NOT NULL DEFAULT 99,commission_enabled INTEGER NOT NULL DEFAULT 1,FOREIGN KEY(category_id) REFERENCES categories(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS tickets(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,status TEXT DEFAULT 'open');
        CREATE TABLE IF NOT EXISTS ticket_messages(id INTEGER PRIMARY KEY AUTOINCREMENT,ticket_id INTEGER NOT NULL,admin_message_id INTEGER NOT NULL,user_message_id INTEGER NOT NULL,created_at TEXT DEFAULT CURRENT_TIMESTAMP,UNIQUE(admin_message_id));
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
        """)
        # Restart-safe migration, preserving existing carts and product IDs.
        c.execute("BEGIN IMMEDIATE")
        duckgo_cols={row[1] for row in c.execute("PRAGMA table_info(duckgo_payments)")}
        if "hidden_at" not in duckgo_cols:
            c.execute("ALTER TABLE duckgo_payments ADD COLUMN hidden_at TEXT")
        cart_sql=c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='cart_items'").fetchone()[0]
        if "100000" not in cart_sql:
            c.execute("CREATE TABLE cart_items_v3(user_id INTEGER NOT NULL,product_id INTEGER NOT NULL,quantity INTEGER NOT NULL DEFAULT 1 CHECK(quantity BETWEEN 1 AND 100000),updated_at TEXT DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(user_id,product_id),FOREIGN KEY(user_id) REFERENCES users(id))")
            c.execute("INSERT INTO cart_items_v3(user_id,product_id,quantity,updated_at) SELECT user_id,product_id,quantity,updated_at FROM cart_items")
            c.execute("DROP TABLE cart_items")
            c.execute("ALTER TABLE cart_items_v3 RENAME TO cart_items")
        review_cols={row[1] for row in c.execute("PRAGMA table_info(order_reviews)").fetchall()}
        if "publication_state" not in review_cols:
            c.execute("ALTER TABLE order_reviews ADD COLUMN publication_state TEXT NOT NULL DEFAULT 'published'")
        order_cols={row[1] for row in c.execute("PRAGMA table_info(orders)").fetchall()}
        if "email" not in order_cols:c.execute("ALTER TABLE orders ADD COLUMN email TEXT DEFAULT ''")
        if "delivery_method" not in order_cols:c.execute("ALTER TABLE orders ADD COLUMN delivery_method TEXT NOT NULL DEFAULT 'email'")
        if "recipient_username" not in order_cols:c.execute("ALTER TABLE orders ADD COLUMN recipient_username TEXT NOT NULL DEFAULT ''")
        c.execute("INSERT OR IGNORE INTO settings VALUES('fee',?)",(os.getenv("COMMISSION_USD","0.90"),))
        c.execute("INSERT OR IGNORE INTO settings VALUES('rate',?)",(os.getenv("USD_RUB_RATE","84.45"),))
        c.execute("INSERT OR IGNORE INTO settings VALUES('rate_updated_at','')")
        c.execute("INSERT OR IGNORE INTO settings VALUES('rate_date','')")
        c.execute("INSERT OR IGNORE INTO settings VALUES('rate_source','CBR')")
        if "express_fee" not in order_cols:c.execute("ALTER TABLE orders ADD COLUMN express_fee REAL NOT NULL DEFAULT 0")
        # Only known timestamps are migrated; do not fabricate historical intermediate steps.
        c.execute("INSERT OR IGNORE INTO order_status_events(order_id,status,created_at) SELECT id,'new',created_at FROM orders")
        c.execute("INSERT OR IGNORE INTO order_status_events(order_id,status,created_at) SELECT id,status,updated_at FROM orders WHERE status!='new'")
        c.execute("INSERT OR IGNORE INTO settings VALUES('referral_reward_percent','5')")
        if not c.execute("SELECT 1 FROM settings WHERE key='referral_5_migration'").fetchone():
            c.execute("UPDATE settings SET value='5' WHERE key='referral_reward_percent'")
            c.execute("INSERT INTO settings VALUES('referral_5_migration','1')")
        for key,value in (("shop_status","open"),("shop_status_note",""),("express_enabled","0"),("express_fee","0")):
            c.execute("INSERT OR IGNORE INTO settings VALUES(?,?)",(key,value))
        c.execute("INSERT OR IGNORE INTO settings VALUES('broadcast_enabled','1')")
        broadcast_cols={row[1] for row in c.execute("PRAGMA table_info(broadcasts)").fetchall()}
        for col in ("photo_url","button_text","button_url"):
            if col not in broadcast_cols:c.execute(f"ALTER TABLE broadcasts ADD COLUMN {col} TEXT DEFAULT ''")
        c.execute("INSERT OR IGNORE INTO settings VALUES('welcome_text','👋 Добро пожаловать в MËPTB Shop! Выбирай игру и нужный товар.')")
        c.execute("INSERT OR IGNORE INTO settings VALUES('store_logo','')")
        c.execute("INSERT OR IGNORE INTO settings VALUES('store_banner','')")
        product_cols={row[1] for row in c.execute("PRAGMA table_info(products)").fetchall()}
        for col,definition in (("start_at","TEXT DEFAULT NULL"),("duration_seconds","INTEGER DEFAULT 0"),("expires_at","TEXT DEFAULT NULL"),("min_quantity","INTEGER NOT NULL DEFAULT 1"),("max_quantity","INTEGER NOT NULL DEFAULT 99"),("commission_enabled","INTEGER NOT NULL DEFAULT 1")):
            if col not in product_cols:c.execute(f"ALTER TABLE products ADD COLUMN {col} {definition}")
        user_cols={row[1] for row in c.execute("PRAGMA table_info(users)").fetchall()}
        if "leaderboard_public" not in user_cols:
            c.execute("ALTER TABLE users ADD COLUMN leaderboard_public INTEGER NOT NULL DEFAULT 0 CHECK(leaderboard_public IN (0,1))")
        c.execute("CREATE INDEX IF NOT EXISTS orders_leaderboard_idx ON orders(status,user_id)")
        if "balance" not in user_cols:
            c.execute("ALTER TABLE users ADD COLUMN balance REAL NOT NULL DEFAULT 0")
        if "referred_by" not in user_cols:
            c.execute("ALTER TABLE users ADD COLUMN referred_by INTEGER DEFAULT NULL")
        if "created_at" not in user_cols:
            c.execute("ALTER TABLE users ADD COLUMN created_at TEXT")
        for table in ('catalogs','categories'):
            cols={row[1] for row in c.execute(f"PRAGMA table_info({table})").fetchall()}
            if 'image_url' not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN image_url TEXT DEFAULT ''")
        if not c.execute("SELECT 1 FROM settings WHERE key='shared_cart_migration_v2'").fetchone():
            if not had_shared_cart:
                c.execute("INSERT OR IGNORE INTO cart_items(user_id,product_id,quantity) SELECT user_id,product_id,MIN(100000,MAX(1,quantity)) FROM polling_cart")
            c.execute("DELETE FROM polling_cart")
            c.execute("INSERT INTO settings(key,value) VALUES('shared_cart_migration_v2','1')")
        if not c.execute("SELECT value FROM settings WHERE key='rename_brawl_catalog_v1'").fetchone():
            c.execute("UPDATE catalogs SET title='BS Supercell Store' WHERE title='Brawl Stars' AND NOT EXISTS(SELECT 1 FROM catalogs WHERE title='BS Supercell Store')")
            c.execute("INSERT INTO settings(key,value) VALUES('rename_brawl_catalog_v1','1')")
        if not c.execute("SELECT id FROM catalogs LIMIT 1").fetchone():
            c.execute("INSERT INTO catalogs(title,emoji) VALUES('BS Supercell Store','🎮'),('OpenAI','🤖')")

def isadmin(uid):
    return bool(ADMIN and uid==ADMIN)

def touch(u):
    with db() as c:
        c.execute("INSERT INTO users(id,username,name,banned,created_at) VALUES(?,?,?,0,CURRENT_TIMESTAMP) ON CONFLICT(id) DO UPDATE SET username=excluded.username,name=excluded.name",(u.id,u.username or "",u.full_name or ""))

def blocked(uid):
    with db() as c:
        r=c.execute("SELECT banned FROM users WHERE id=?",(uid,)).fetchone()
        return bool(r and r[0])


INDEPENDENT_PREMIUM_EMOJI_IDS={
    "✈️":"5330237710655306682","✈":"5330237710655306682",
    "🌟":"5848259999763011021","🔔":"5789440723292000849",
}
PREMIUM_BUTTON_EMOJI_IDS={
 "✨":"5282843764451195532","🛍":"5193065010795911968","🛒":"5400090058030075645","📦":"5381975814415866082","💳":"5231449120635370684","🎁":"5260399854500191689","🎧":"5444965061749644170","⚙️":"5341715473882955310","⭐":"5337080053119336309",
 "🎮":"5384283105207001296","🤖":"5310259124817134249"
}
PREMIUM_TEXT_EMOJI_IDS={"💎":"5294356901029486188","💳":"5213473832098084979","✉️":"5913236481220022288","ℹ️":"5334544901428229844","🛍️":"5193065010795911968","🛍":"5193065010795911968","⬅️":"5219861831446705632","🖤":"5289738763214297483","🗣️":"5787190061644647815","⭐":"5438496463044752972"}
PREMIUM_BUTTON_EMOJI_IDS.update(INDEPENDENT_PREMIUM_EMOJI_IDS)
PREMIUM_TEXT_EMOJI_IDS.update(INDEPENDENT_PREMIUM_EMOJI_IDS)
def catalog_emoji_id(emoji):
    return PREMIUM_BUTTON_EMOJI_IDS.get(str(emoji or "").strip()) or standard_emoji_id(emoji)
def standard_emoji_id(emoji):
    value=str(emoji or "").strip()
    return PREMIUM_TEXT_EMOJI_IDS.get(value) or PREMIUM_BUTTON_EMOJI_IDS.get(value)

def premium_text(value):
    keys=sorted(PREMIUM_TEXT_EMOJI_IDS,key=len,reverse=True)
    pattern="|".join(re.escape(key) for key in keys)
    return re.sub(pattern,lambda m: '<tg-emoji emoji-id="'+PREMIUM_TEXT_EMOJI_IDS[m[0]]+'">'+m[0]+'</tg-emoji>',str(value or ""))

def kb(uid):
    rows=[]
    if URL.startswith("https://") and "YOUR-DOMAIN" not in URL:
        rows.append([InlineKeyboardButton(text="Открыть Mini App",web_app=WebAppInfo(url=APP_URL),style="danger",icon_custom_emoji_id="5282843764451195532")])
    rows += [[InlineKeyboardButton(text="Каталог",callback_data="catalogs",icon_custom_emoji_id="5193065010795911968"),InlineKeyboardButton(text="Корзина",callback_data="pollcart",icon_custom_emoji_id="5400090058030075645")],[InlineKeyboardButton(text="Избранное",callback_data="favorites",icon_custom_emoji_id="5337080053119336309"),InlineKeyboardButton(text="Покупки",callback_data="myorders",icon_custom_emoji_id="5381975814415866082")],[InlineKeyboardButton(text="Баланс",callback_data="balance",icon_custom_emoji_id="5231449120635370684"),InlineKeyboardButton(text="Пополнить баланс",callback_data="topup_start",style="success")],[InlineKeyboardButton(text="Рефералы",callback_data="referrals",icon_custom_emoji_id="5260399854500191689"),InlineKeyboardButton(text="Поддержка",callback_data="support",icon_custom_emoji_id="5444965061749644170")]]
    rows.append([InlineKeyboardButton(text="Статус магазина",callback_data="shop_status"),InlineKeyboardButton(text="Запросить товар",callback_data="product_request")])
    rows.append([InlineKeyboardButton(text="Отзывы",url="https://t.me/MEPTB_SHOP_OTZOV",icon_custom_emoji_id="5271604874419647061")])
    if isadmin(uid):
        rows.append([InlineKeyboardButton(text="Админ-панель",callback_data="admin",icon_custom_emoji_id="5341715473882955310")])
    rows.append([InlineKeyboardButton(text="DSS",url="https://t.me/DSStore_APP",style="primary",icon_custom_emoji_id="5454232261144616726")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

@dp.message(CommandStart())
async def start(m):
    touch(m.from_user)
    clear_input(m.from_user.id)
    start_arg=(m.text or "").split(maxsplit=1)
    if len(start_arg)>1 and start_arg[1]=="website_login":
        if m.chat.type!="private" or blocked(m.from_user.id):
            return
        code=secrets.token_urlsafe(24)
        with db() as c:
            c.execute("DELETE FROM website_codes WHERE expires<=? OR user_id=?",(int(time.time()),m.from_user.id))
            c.execute("INSERT INTO website_codes VALUES(?,?,?)",(website_digest(code),m.from_user.id,int(time.time())+300))
        return await m.answer("Код входа на сайт MËPTB Shop (5 минут, один раз):\n<code>"+code+"</code>\n\nВведи его только на "+html.escape(WEBSITE_ORIGIN)+". Никому не пересылай код.",parse_mode="HTML")
    if len(start_arg)>1 and start_arg[1].startswith("ref_"):
        try:
            referrer=int(start_arg[1][4:])
            if referrer!=m.from_user.id:
                with db() as c:
                    c.execute("UPDATE users SET referred_by=? WHERE id=? AND referred_by IS NULL AND NOT EXISTS(SELECT 1 FROM orders WHERE user_id=?) AND EXISTS(SELECT 1 FROM users WHERE id=?)",(referrer,m.from_user.id,m.from_user.id,referrer))
        except (ValueError,TypeError):pass
    if blocked(m.from_user.id):
        return await m.answer("⛔ Доступ ограничен.")
    await m.answer(premium_text("🖤 <b>MËPTB Shop</b>\nИгровые товары и цифровые услуги.")+"\n\n"+shop_status_text(),reply_markup=kb(m.from_user.id),parse_mode="HTML")

@dp.message(Command("cancel"))
async def cancel_input(m):
    clear_input(m.from_user.id)
    await m.answer("Действие отменено.",reply_markup=kb(m.from_user.id))

@dp.message(Command("app"))
async def open_app(m):
    if not URL.startswith("https://") or "YOUR-DOMAIN" in URL:
        return await m.answer("Mini App пока не настроен. Проверь WEBAPP_URL в переменных окружения: нужен публичный HTTPS-адрес.")
    keyboard=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть MËPTB Shop",web_app=WebAppInfo(url=APP_URL),style="danger",icon_custom_emoji_id="5282843764451195532")]])
    await m.answer("🖤 Нажми кнопку ниже, чтобы открыть магазин внутри Telegram.",reply_markup=keyboard)

@dp.message(Command("id"))
async def ident(m):
    await m.answer(f"Твой ID: <code>{m.from_user.id}</code>",parse_mode="HTML")

@dp.callback_query(F.data=="home")
async def home(q):
    clear_input(q.from_user.id)
    await q.message.edit_text(premium_text("🖤 MËPTB Shop")+"\n\n"+shop_status_text(),reply_markup=kb(q.from_user.id),parse_mode="HTML")
    await q.answer()

@dp.callback_query(F.data=="catalogs")
async def catalogs(q):
    with db() as c:
        rows=c.execute("SELECT * FROM catalogs ORDER BY id").fetchall()
    buttons=[[InlineKeyboardButton(text=r["title"],callback_data=f"cat:{r['id']}",icon_custom_emoji_id=catalog_emoji_id(r["emoji"]))] for r in rows]
    buttons.append([InlineKeyboardButton(text="Назад",callback_data="home",icon_custom_emoji_id="5219861831446705632")])
    await q.message.edit_text(premium_text("🛍 Выбери каталог:"),reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode="HTML")
    await q.answer()

@dp.callback_query(F.data.startswith("cat:"))
async def cat(q):
    i=int(q.data.split(":")[1])
    with db() as c:
        r=c.execute("SELECT * FROM catalogs WHERE id=?",(i,)).fetchone()
        rows=c.execute("SELECT * FROM categories WHERE catalog_id=?",(i,)).fetchall()
    if not r:
        return await q.answer("Не найдено",show_alert=True)
    b=[[InlineKeyboardButton(text=x["title"],callback_data=f"category:{x['id']}",icon_custom_emoji_id=standard_emoji_id(x["emoji"]))] for x in rows]
    b.append([InlineKeyboardButton(text="Назад",callback_data="catalogs",icon_custom_emoji_id="5219861831446705632")])
    await q.message.edit_text(f"{premium_text(html.escape(str(r['emoji'] or '')))} {premium_text(html.escape(str(r['title'] or '')))} — категории:",reply_markup=InlineKeyboardMarkup(inline_keyboard=b),parse_mode="HTML")
    await q.answer()

@dp.callback_query(F.data.startswith("category:"))
async def category(q):
    parts=q.data.split(":")
    try:i=int(parts[1]);page=max(0,int(parts[2])) if len(parts)>2 else 0
    except (ValueError,IndexError):return await q.answer("Категория не найдена.",show_alert=True)
    with db() as c:
        r=c.execute("SELECT * FROM categories WHERE id=?",(i,)).fetchone()
        archive_unavailable_products(c)
        rows=c.execute("SELECT * FROM products WHERE category_id=? AND active=1 AND "+product_available_clause()+" ORDER BY id",(i,)).fetchall()
        commission=current_commission(c)
    if not r:return await q.answer("Не найдено",show_alert=True)
    page_size=12
    page=min(page,max(0,(len(rows)-1)//page_size))
    text=f"{premium_text(html.escape(str(r['emoji'] or '')))} <b>{premium_text(html.escape(str(r['title'] or '')))}</b>\n"
    buttons=[]
    for p in rows[page*page_size:(page+1)*page_size]:
        stock="∞" if p["stock"]==0 else str(p["stock"])
        text+=f"\n<b>{premium_text(html.escape(p['title'][:100]))}</b> · {unit_price(p,commission):.2f} ₽/шт · от {p['min_quantity']} шт · Остаток: {stock}"
        buttons.append([InlineKeyboardButton(text=p["title"][:90],callback_data=f"product:{p['id']}",icon_custom_emoji_id="5334544901428229844")])
    if not rows:text+="\nПока товаров нет."
    nav=[]
    if page:nav.append(InlineKeyboardButton(text="←",callback_data=f"category:{i}:{page-1}"))
    if (page+1)*page_size<len(rows):nav.append(InlineKeyboardButton(text="→",callback_data=f"category:{i}:{page+1}"))
    if nav:buttons.append(nav)
    buttons.append([InlineKeyboardButton(text="Назад",callback_data=f"cat:{r['catalog_id']}",icon_custom_emoji_id="5219861831446705632")])
    await q.message.edit_text(text,reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode="HTML")
    await q.answer()

@dp.callback_query(F.data.startswith("product:"))
async def product(q):
    i=int(q.data.split(":")[1])
    with db() as c:
        archive_unavailable_products(c)
        p=c.execute("SELECT * FROM products WHERE id=? AND active=1 AND "+product_available_clause(),(i,)).fetchone()
        fee=float(c.execute("SELECT value FROM settings WHERE key='fee'").fetchone()[0])
        rate=float(c.execute("SELECT value FROM settings WHERE key='rate'").fetchone()[0])
    if not p:
        return await q.answer("Товар недоступен",show_alert=True)
    commission=commission_rub(fee,rate) if p["commission_enabled"] else 0
    total=unit_price(p,commission)
    stock="∞" if p["stock"]==0 else str(p["stock"])
    maximum=quantity_limit(p)
    fee_text=f"{fee:.2f} USD ({commission:.2f} ₽)" if p["commission_enabled"] else "Без комиссии"
    text=f"🛒 <b>{premium_text(html.escape(str(p['title'] or '')))}</b>\n{premium_text(html.escape(str(p['description'] or '')))}\n\nЦена за 1 шт: {p['price']:.2f} ₽\nКомиссия за 1 шт: {fee_text}\n<b>Итого за 1 шт: {total:.2f} ₽</b>\nМинимум: {p['min_quantity']} шт · Максимум: {maximum} шт\nНаличие: {stock}"
    b=[[InlineKeyboardButton(text="🛒 В корзину",callback_data=f"polladd:{p['id']}"),InlineKeyboardButton(text="🔢 Выбрать количество",callback_data=f"pollqty:{p['id']}")],[InlineKeyboardButton(text="⭐ В избранное",callback_data=f"favadd:{p['id']}")],[InlineKeyboardButton(text="🛒 Открыть корзину",callback_data="pollcart")],[InlineKeyboardButton(text="⬅️ Назад",callback_data=f"category:{p['category_id']}")]]
    await q.message.edit_text(text,reply_markup=InlineKeyboardMarkup(inline_keyboard=b),parse_mode="HTML")
    await q.answer()

@dp.callback_query(F.data=="support")
async def support(q):
    clear_input(q.from_user.id)
    touch(q.from_user)
    with db() as c:
        r=c.execute("SELECT id FROM tickets WHERE user_id=? AND status='open' ORDER BY id DESC LIMIT 1",(q.from_user.id,)).fetchone()
        tid=r[0] if r else c.execute("INSERT INTO tickets(user_id) VALUES(?)",(q.from_user.id,)).lastrowid
    await q.message.answer(f"🎧 Обращение #{tid} открыто. Напиши сюда сообщение или прикрепи файл — сотрудник магазина ответит прямо в этом чате.")
    if ADMIN:
        try:
            await bot.send_message(ADMIN,f"🆕 Обращение #{tid}\nПользователь: {q.from_user.full_name} (ID {q.from_user.id})\nЧтобы ответить, нажми «Ответить» на пересланном сообщении покупателя.")
        except Exception:
            logging.exception("Could not notify admin about support ticket")
    await q.answer()

def update_polling_cart(uid,pid,quantity=None,delta=1):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        ensure_user_row(c,uid)
        archive_unavailable_products(c)
        p=c.execute("SELECT * FROM products WHERE id=? AND active=1 AND "+product_available_clause(),(pid,)).fetchone()
        row=c.execute("SELECT quantity FROM cart_items WHERE user_id=? AND product_id=?",(uid,pid)).fetchone()
        if quantity==0:
            c.execute("DELETE FROM cart_items WHERE user_id=? AND product_id=?",(uid,pid))
            return 0
        if not p:raise ValueError("Товар недоступен.")
        if row is None and c.execute("SELECT COUNT(*) FROM cart_items WHERE user_id=?",(uid,)).fetchone()[0]>=MAX_CART_PRODUCTS:
            raise ValueError("Максимум 50 разных товаров в корзине.")
        if quantity is None:
            if row is None and delta<0:return 0
            qty=row["quantity"]+delta if row else p["min_quantity"]
            if delta<0 and qty<p["min_quantity"]:
                if p["min_quantity"]>1:raise ValueError(f"Минимум {p['min_quantity']} шт. Для удаления нажми ✕.")
                c.execute("DELETE FROM cart_items WHERE user_id=? AND product_id=?",(uid,pid))
                return 0
        else:qty=strict_int(quantity,"Количество")
        validate_quantity(p,qty)
        c.execute("INSERT INTO cart_items(user_id,product_id,quantity,updated_at) VALUES(?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(user_id,product_id) DO UPDATE SET quantity=excluded.quantity,updated_at=CURRENT_TIMESTAMP",(uid,pid,qty))
        return qty

def add_polling_cart(uid,pid):
    return update_polling_cart(uid,pid)

@dp.callback_query(F.data.startswith("polladd:"))
async def polling_add_cart(q):
    try:
        pid=int(q.data.split(":")[1]);touch(q.from_user)
        qty=add_polling_cart(q.from_user.id,pid)
    except ValueError as exc:
        return await q.answer(str(exc),show_alert=True)
    await q.answer(f"В корзине: {qty} шт.")

def polling_cart_content(uid,page=0):
    with db() as c:
        archive_unavailable_products(c)
        c.execute("DELETE FROM cart_items WHERE user_id=? AND product_id NOT IN (SELECT id FROM products WHERE active=1 AND "+product_available_clause()+")",(uid,))
        rows=c.execute("SELECT p.*,pc.quantity FROM cart_items pc JOIN products p ON p.id=pc.product_id WHERE pc.user_id=? AND p.active=1 AND "+product_available_clause()+" ORDER BY p.id",(uid,)).fetchall()
        fee=current_commission(c)
    total=money(sum(Decimal(str(line_price(p,p["quantity"],fee))) for p in rows))
    invalid=False
    for p in rows:
        try:validate_quantity(p,p["quantity"])
        except ValueError:invalid=True
    size=8;page=min(max(0,page),max(0,(len(rows)-1)//size))
    text="🛒 <b>Твоя корзина</b>\n"
    buttons=[]
    for p in rows[page*size:(page+1)*size]:
        valid=True
        try:validate_quantity(p,p["quantity"])
        except ValueError:valid=False
        text+=f"\n<b>{html.escape(p['title'])}</b> × {p['quantity']} — {line_price(p,p['quantity'],fee):.2f} ₽"
        if not valid:text+=f"\n⚠️ Выбери от {p['min_quantity']} до {quantity_limit(p)} шт."
        if not p["commission_enabled"]:text+=" · без комиссии"
        buttons.append([InlineKeyboardButton(text=f"− {p['title'][:18]}",callback_data=f"pollminus:{p['id']}:{page}"),InlineKeyboardButton(text=f"{p['quantity']} шт",callback_data=f"pollqty:{p['id']}"),InlineKeyboardButton(text="+",callback_data=f"pollplus:{p['id']}:{page}"),InlineKeyboardButton(text="✕",callback_data=f"pollremove:{p['id']}:{page}")])
    nav=[]
    if page:nav.append(InlineKeyboardButton(text="←",callback_data=f"pollcart:{page-1}"))
    if (page+1)*size<len(rows):nav.append(InlineKeyboardButton(text="→",callback_data=f"pollcart:{page+1}"))
    if nav:buttons.append(nav)
    text+=(f"\n\n<b>Итого: {total:.2f} ₽</b>" if rows else "\nКорзина пока пуста.")
    if invalid:text+="\n⚠️ Измени количество отмеченных товаров перед оплатой."
    if rows and not invalid:buttons.append([InlineKeyboardButton(text="✅ Оформить заказ",callback_data="pollcheckout")])
    buttons += [[InlineKeyboardButton(text="🛍 Каталог",callback_data="catalogs")],[InlineKeyboardButton(text="Главное меню",callback_data="home",icon_custom_emoji_id="5219861831446705632")]]
    return text,InlineKeyboardMarkup(inline_keyboard=buttons)

@dp.callback_query((F.data=="pollcart")|F.data.startswith("pollcart:"))
async def polling_cart_view(q):
    clear_input(q.from_user.id)
    try:page=int(q.data.split(":")[1]) if ":" in q.data else 0
    except ValueError:page=0
    text,markup=polling_cart_content(q.from_user.id,page)
    await q.message.edit_text(text,reply_markup=markup,parse_mode="HTML");await q.answer()

@dp.callback_query(F.data.startswith(("pollminus:","pollplus:","pollremove:")))
async def polling_cart_change(q):
    try:
        parts=q.data.split(":");action,pid=parts[0],int(parts[1]);page=int(parts[2]) if len(parts)>2 else 0
        if action=="pollremove":update_polling_cart(q.from_user.id,pid,quantity=0)
        else:update_polling_cart(q.from_user.id,pid,delta=1 if action=="pollplus" else -1)
    except (ValueError,IndexError) as exc:return await q.answer(str(exc),show_alert=True)
    text,markup=polling_cart_content(q.from_user.id,page)
    await q.message.edit_text(text,reply_markup=markup,parse_mode="HTML");await q.answer()

@dp.callback_query(F.data.startswith("pollqty:"))
async def polling_quantity_start(q):
    try:pid=int(q.data.split(":")[1])
    except (ValueError,IndexError):return await q.answer("Товар не найден.",show_alert=True)
    with db() as c:
        p=c.execute("SELECT * FROM products WHERE id=? AND active=1 AND "+product_available_clause(),(pid,)).fetchone()
    if not p:return await q.answer("Товар недоступен.",show_alert=True)
    touch(q.from_user);clear_input(q.from_user.id);POLL_QUANTITY_INPUT[q.from_user.id]=pid
    await q.message.answer(f"🔢 {p['title']}\nВведи количество от {p['min_quantity']} до {quantity_limit(p)} шт. или /cancel.")
    await q.answer()

def quote_cart(c,uid):
    quantities=c.execute("SELECT product_id,quantity FROM cart_items WHERE user_id=? ORDER BY product_id",(uid,)).fetchall()
    if not quantities:raise ValueError("Корзина пуста.")
    archive_unavailable_products(c)
    fee=current_commission(c)
    lines=[]
    for item in quantities:
        qty=item["quantity"]
        p=c.execute("SELECT * FROM products WHERE id=? AND active=1 AND "+product_available_clause(),(item["product_id"],)).fetchone()
        if not p:raise ValueError("Один из товаров больше недоступен. Обнови корзину.")
        validate_quantity(p,qty)
        lines.append((p,qty,unit_price(p,fee),line_price(p,qty,fee)))
    total=money(sum(Decimal(str(line)) for _,_,_,line in lines))
    return lines,total

SHOP_STATUS_LABELS={"open":"Открыт","busy":"Высокая нагрузка","closed":"Технический перерыв"}
ORDER_STATUS_LABELS={"new":"Заказ оформлен","processing":"Принят в работу","executing":"Выполняется","completed":"Выполнен","cancelled":"Отменён — средства возвращены"}
REQUEST_STATUS_LABELS={"new":"На рассмотрении","planned":"Запланирован","closed":"Закрыт"}

def shop_operations(c):
    settings={r["key"]:r["value"] for r in c.execute("SELECT key,value FROM settings WHERE key IN ('shop_status','shop_status_note','express_enabled','express_fee')")}
    status=settings.get("shop_status","open")
    fee=money(settings.get("express_fee","0"))
    enabled=settings.get("express_enabled")=="1" and fee>0
    return {"status":status,"label":SHOP_STATUS_LABELS.get(status,"Открыт"),"note":settings.get("shop_status_note",""),
            "express_enabled":enabled,"express_fee":fee,"express_available":enabled and status!="closed"}

def shop_status_text():
    with db() as c:ops=shop_operations(c)
    return "Статус магазина: "+html.escape(ops["label"])+(("\n"+html.escape(ops["note"])) if ops["note"] else "")

def checkout_order(uid,recipient,expected_items=None,expected_total=None,*,delivery_method="email",express=False):
    recipient=normalize_recipient(delivery_method,recipient)
    email=recipient if delivery_method=="email" else ""
    username=recipient if delivery_method=="telegram" else ""
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        ensure_user_row(c,uid)
        user=c.execute("SELECT balance,banned FROM users WHERE id=?",(uid,)).fetchone()
        if user["banned"]:raise ValueError("Доступ ограничен.")
        ops=shop_operations(c)
        if ops["status"]=="closed":raise CartChangedError("Магазин на техническом перерыве. Новые заказы временно недоступны.")
        if type(express) is not bool:raise ValueError("Некорректный выбор EXPRESS.")
        if express and not ops["express_available"]:raise CartChangedError("MËPTB EXPRESS сейчас недоступен. Обнови корзину.")
        express_fee=ops["express_fee"] if express else 0
        try:lines,total=quote_cart(c,uid)
        except ValueError as exc:
            if expected_items is not None:raise CartChangedError(str(exc)) from exc
            raise
        total=money(Decimal(str(total))+Decimal(str(express_fee)))
        if express and (expected_items is None or expected_total is None):raise ValueError("Подтверди актуальную стоимость EXPRESS.")
        if expected_items is not None and cart_quantities(expected_items)!={p["id"]:qty for p,qty,_,_ in lines}:
            raise CartChangedError("Корзина изменилась. Обнови её и проверь товары перед оплатой.")
        if expected_total is not None:
            try:quoted=float(expected_total)
            except (TypeError,ValueError):raise ValueError("Некорректная сумма заказа.")
            if not math.isfinite(quoted) or quoted<0 or abs(quoted-total)>0.000001:
                raise CartChangedError("Цена заказа изменилась. Обнови корзину и проверь сумму перед оплатой.")
        bal=float(user["balance"] or 0)
        if bal<total:raise ValueError(f"Недостаточно средств. Нужно {total:.2f} ₽, баланс {bal:.2f} ₽.")
        oid=c.execute("INSERT INTO orders(user_id,status,total,email,delivery_method,recipient_username,express_fee) VALUES(?,'new',?,?,?,?,?)",(uid,total,email,delivery_method,username,express_fee)).lastrowid
        c.execute("INSERT INTO order_status_events(order_id,status) VALUES(?,'new')",(oid,))
        for p,qty,unit,line in lines:
            c.execute("INSERT INTO order_items(order_id,product_id,title,unit_price,quantity,line_total) VALUES(?,?,?,?,?,?)",(oid,p["id"],p["title"],unit,qty,line))
            if p["stock"]!=0:c.execute("UPDATE products SET stock=CASE WHEN stock=? THEN -1 ELSE stock-? END WHERE id=?",(qty,qty,p["id"]))
        cur=c.execute("UPDATE users SET balance=ROUND(balance-?,2) WHERE id=? AND balance>=?",(total,uid,total))
        if cur.rowcount!=1:raise ValueError("Недостаточно средств для оплаты.")
        c.execute("INSERT INTO balance_transactions(user_id,amount,type,description,order_id) VALUES(?,?,'purchase',?,?)",(uid,-total,f"Оплата заказа #{oid}",oid))
        c.execute("DELETE FROM cart_items WHERE user_id=?",(uid,))
    return oid,total,lines

def delivery_label(method,recipient):
    return ("✈️ Telegram: " if method=="telegram" else "📧 Email: ")+recipient

def order_delivery(o):
    method=o["delivery_method"]
    recipient=o["recipient_username"] if method=="telegram" else o["email"]
    return delivery_label(method,recipient or "не указан")

async def notify_order(uid,oid,total,lines,recipient,delivery_method="email"):
    if not ADMIN:return
    try:
        user=db_user(uid)
        name=html.escape(user["name"] or "Покупатель")
        username=html.escape("@"+user["username"] if user["username"] else "не указан")
        details="\n".join(f"• {html.escape(p['title'])} × {qty} — {line:.2f} ₽" for p,qty,unit,line in lines)
        with db() as c:priority=c.execute("SELECT express_fee FROM orders WHERE id=?",(oid,)).fetchone()
        express_fee=float(priority["express_fee"]) if priority else 0
        if express_fee:details+=f"\n⚡ MËPTB EXPRESS — {express_fee:.2f} ₽"
        title="⚡ MËPTB EXPRESS · ПРИОРИТЕТ" if express_fee else "🛒 НОВЫЙ ЗАКАЗ"
        await bot.send_message(ADMIN,f"<b>{title} #{oid}</b>\n\nПокупатель: {name}\n{html.escape(delivery_label(delivery_method,'').strip())} <code>{html.escape(recipient)}</code>\nUsername покупателя: {username}\nTelegram ID: <code>{uid}</code>\n\n{details}\n\n<b>Итого: {total:.2f} ₽</b>\nОплата с баланса. Статус: Новый",parse_mode="HTML")
    except Exception:logging.exception("Order notification failed")

@dp.callback_query(F.data=="pollcheckout")
async def polling_checkout(q):
    uid=q.from_user.id;touch(q.from_user)
    if blocked(uid):return await q.answer("Доступ ограничен.",show_alert=True)
    try:
        with db() as c:
            ops=shop_operations(c)
            if ops["status"]=="closed":raise ValueError("Магазин временно закрыт.")
            lines,total=quote_cart(c,uid)
    except ValueError as exc:return await q.answer(str(exc),show_alert=True)
    clear_input(uid)
    await send_polling_checkout_options(q,lines,total,ops,False)

async def send_polling_checkout_options(q,lines,subtotal,ops,express):
    uid=q.from_user.id;nonce=uuid.uuid4().hex[:12]
    total=money(Decimal(str(subtotal))+Decimal(str(ops["express_fee"] if express else 0)))
    POLL_CHECKOUT_QUOTES[uid]=([{"product_id":p["id"],"quantity":qty} for p,qty,_,_ in lines],total,nonce,express)
    buttons=[[InlineKeyboardButton(text="📧 На почту",callback_data=f"polldelivery:email:{nonce}")],
             [InlineKeyboardButton(text="✈️ В Telegram",callback_data=f"polldelivery:telegram:{nonce}")]]
    if ops["express_available"]:
        buttons.append([InlineKeyboardButton(text="Обычный заказ" if express else f"⚡ MËPTB EXPRESS +{ops['express_fee']:.2f} ₽",callback_data=f"pollexpress:{nonce}")])
    buttons.append([InlineKeyboardButton(text="Отмена",callback_data="pollcart")])
    detail=f"\nMËPTB EXPRESS: +{ops['express_fee']:.2f} ₽ · приоритет в очереди, без гарантии срока." if express else ""
    await q.message.answer(f"Итого: {total:.2f} ₽.{detail}\nКуда доставить заказ?",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await q.answer()

@dp.callback_query(F.data.startswith("pollexpress:"))
async def polling_express_choice(q):
    uid=q.from_user.id;quote=POLL_CHECKOUT_QUOTES.get(uid)
    if not quote or quote[2]!=q.data.split(":",1)[1]:return await q.answer("Начни оформление заново.",show_alert=True)
    try:
        with db() as c:
            ops=shop_operations(c)
            if not ops["express_available"]:raise ValueError("MËPTB EXPRESS недоступен.")
            lines,total=quote_cart(c,uid)
    except ValueError as exc:return await q.answer(str(exc),show_alert=True)
    express=not quote[3];clear_input(uid)
    await send_polling_checkout_options(q,lines,total,ops,express)

@dp.callback_query(F.data.startswith("polldelivery:"))
async def polling_delivery_choice(q):
    uid=q.from_user.id
    try:_,method,nonce=q.data.split(":",2)
    except ValueError:return await q.answer("Некорректный способ доставки.",show_alert=True)
    quote=POLL_CHECKOUT_QUOTES.get(uid)
    if not quote or quote[2]!=nonce or method not in ("email","telegram"):
        return await q.answer("Открой корзину и начни оформление заново.",show_alert=True)
    POLL_RECIPIENT_INPUT[uid]=method
    POLL_RECIPIENT_CONFIRM.pop(uid,None)
    prompt=("📧 Введи почту получателя, например player@example.com." if method=="email" else
            "✈️ Введи @username получателя в Telegram: свой или друга, если это подарок.")
    await q.message.answer(prompt+"\nПроверь данные. Никому не передавай пароли и коды подтверждения. /cancel — отменить.")
    await q.answer()

@dp.callback_query(F.data.startswith("pollpay:"))
async def polling_checkout_confirm(q):
    uid=q.from_user.id;nonce=q.data.split(":",1)[1]
    quote=POLL_CHECKOUT_QUOTES.get(uid);pending=POLL_RECIPIENT_CONFIRM.get(uid)
    if not quote or not pending or pending[2]!=nonce:
        return await q.answer("Подтверждение устарело. Открой корзину.",show_alert=True)
    method,recipient,_=pending
    clear_input(uid)
    try:
        oid,total,lines=checkout_order(uid,recipient,quote[0],quote[1],delivery_method=method,express=quote[3] if len(quote)>3 else False)
    except ValueError as exc:return await q.answer(str(exc),show_alert=True)
    try:await q.answer("Заказ оформлен")
    except Exception:logging.exception("Could not acknowledge paid order")
    await notify_order(uid,oid,total,lines,recipient,method)
    await q.message.answer(f"✅ Заказ #{oid} оформлен! Сумма: {total:.2f} ₽.\n{delivery_label(method,recipient)}")

@dp.callback_query(F.data=="favorites")
async def polling_favorites(q):
    with db() as c:
        rows=c.execute("SELECT p.* FROM favorites f JOIN products p ON p.id=f.product_id WHERE f.user_id=? AND p.active=1 AND "+product_available_clause()+" ORDER BY f.created_at DESC",(q.from_user.id,)).fetchall()
        fee=current_commission(c)
    buttons=[[InlineKeyboardButton(text=f"🛒 {x['title']} · {unit_price(x,fee):.2f} ₽/шт",callback_data=f"product:{x['id']}"),InlineKeyboardButton(text="✖",callback_data=f"favremove:{x['id']}")] for x in rows]
    buttons.append([InlineKeyboardButton(text="⬅️ Главное меню",callback_data="home")])
    await q.message.edit_text("⭐ <b>Избранное</b>\n"+("\n".join("• "+html.escape(x["title"]) for x in rows) if rows else "Пока ничего не добавлено."),reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode="HTML")
    await q.answer()

@dp.callback_query(F.data.startswith("favremove:"))
async def polling_fav_remove(q):
    pid=int(q.data.split(":")[1])
    with db() as c:c.execute("DELETE FROM favorites WHERE user_id=? AND product_id=?",(q.from_user.id,pid))
    await polling_favorites(q)

@dp.callback_query(F.data.startswith("favadd:"))
async def polling_fav_add(q):
    pid=int(q.data.split(":")[1])
    with db() as c:
        if not c.execute("SELECT 1 FROM products WHERE id=? AND active=1 AND "+product_available_clause(),(pid,)).fetchone():
            return await q.answer("Товар недоступен.",show_alert=True)
        c.execute("INSERT OR IGNORE INTO favorites(user_id,product_id) VALUES(?,?)",(q.from_user.id,pid))
    await q.answer("Добавлено в избранное.")

REVIEW_INPUT={}
PRODUCT_REQUEST_INPUT=set()
def clear_input(uid):
    PRODUCT_REQUEST_INPUT.discard(uid)
    TOPUP_INPUT.discard(uid)
    DUCKGO_INPUT.discard(uid)
    POLL_RECIPIENT_INPUT.pop(uid,None)
    POLL_RECIPIENT_CONFIRM.pop(uid,None)
    POLL_QUANTITY_INPUT.pop(uid,None)
    POLL_CHECKOUT_QUOTES.pop(uid,None)
    REVIEW_INPUT.pop(uid,None)


@dp.callback_query(F.data.startswith("review:"))
async def polling_review_start(q):
    try: oid=int(q.data.split(":",1)[1])
    except (ValueError,IndexError): return await q.answer("Некорректный заказ.",show_alert=True)
    with db() as c:
        order=c.execute("SELECT id,status FROM orders WHERE id=? AND user_id=?",(oid,q.from_user.id)).fetchone()
        existing=c.execute("SELECT 1 FROM order_reviews WHERE order_id=?",(oid,)).fetchone()
    if not order or order["status"]!="completed": return await q.answer("Оставить отзыв можно только после выполненного заказа.",show_alert=True)
    if existing: return await q.answer("Отзыв на этот заказ уже оставлен.",show_alert=True)
    buttons=[[InlineKeyboardButton(text=f"{'⭐'*n}{'☆'*(5-n)}",callback_data=f"reviewrate:{oid}:{n}")] for n in range(5,0,-1)]
    await q.message.answer("Оцени покупку от 1 до 5 звёзд:",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await q.answer()

@dp.callback_query(F.data.startswith("reviewrate:"))
async def polling_review_rating(q):
    try: _,oid_s,rating_s=q.data.split(":");oid=int(oid_s);rating=int(rating_s)
    except (ValueError,TypeError): return await q.answer("Некорректная оценка.",show_alert=True)
    if rating not in range(1,6): return await q.answer("Оценка должна быть от 1 до 5.",show_alert=True)
    with db() as c:
        order=c.execute("SELECT id,status FROM orders WHERE id=? AND user_id=?",(oid,q.from_user.id)).fetchone()
        exists=c.execute("SELECT 1 FROM order_reviews WHERE order_id=?",(oid,)).fetchone()
    if not order or order["status"]!="completed" or exists: return await q.answer("Этот заказ больше нельзя оценить.",show_alert=True)
    clear_input(q.from_user.id)
    REVIEW_INPUT[q.from_user.id]=(oid,rating)
    await q.message.answer("Напиши комментарий к отзыву или нажми «Без комментария».",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Без комментария",callback_data=f"review_skip:{oid}")]]))
    await q.answer()

async def publish_polling_review(user,oid,rating,comment):
    if rating not in range(1,6):raise ValueError("Оценка должна быть от 1 до 5.")
    comment=str(comment or "")[:1500]
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        order=c.execute("SELECT o.id,o.total,o.status,o.express_fee,u.username FROM orders o LEFT JOIN users u ON u.id=o.user_id WHERE o.id=? AND o.user_id=?",(oid,user.id)).fetchone()
        if not order or order["status"]!="completed": raise ValueError("Отзыв доступен только после выполненного заказа.")
        cur=c.execute("INSERT OR IGNORE INTO order_reviews(order_id,user_id,rating,comment,publication_state) VALUES(?,?,?,?,'pending')",(oid,user.id,rating,comment[:1500]))
        if cur.rowcount!=1: raise ValueError("На этот заказ уже оставлен отзыв.")
        items=c.execute("SELECT title,quantity,line_total FROM order_items WHERE order_id=?",(oid,)).fetchall()
    uname="@"+order["username"] if order["username"] else "Покупатель"
    entries=[f"{x['title']}"+(f" × {x['quantity']}" if x['quantity']>1 else "")+f" — {float(x['line_total']):.2f} ₽" for x in items]
    if order["express_fee"]:entries.append(f"MËPTB EXPRESS — {order['express_fee']:.2f} ₽")
    purchase="\n".join(entries)
    if len(purchase)>1900:
        shown=[]
        for entry in entries:
            if sum(len(x)+1 for x in shown)+len(entry)>1800:break
            shown.append(entry)
        purchase="\n".join(shown)+f"\n… и ещё {len(entries)-len(shown)} позиций"
    stars="⭐"*rating+"★"*(5-rating)
    safe_comment=html.escape(comment.strip()) if comment.strip() else "без комментария"
    message=premium_text(f"🗣️ <b>Отзыв от <i>{html.escape(uname)}</i> №{oid}</b>\n\n🛍️ <b>Покупка:</b>\n{html.escape(purchase)}\n\n<b>Итого: {float(order['total']):.2f} ₽</b>\n\n<b>{stars}</b>\n<blockquote>{safe_comment}</blockquote>")
    try:
        await bot.send_message(-1005757459127,message,parse_mode="HTML")
    except (TelegramBadRequest,TelegramForbiddenError,TelegramRetryAfter):
        # Telegram explicitly rejected delivery; allow the buyer to retry.
        with db() as c:
            c.execute("DELETE FROM order_reviews WHERE order_id=? AND user_id=? AND id=?",(oid,user.id,cur.lastrowid))
        raise ValueError("Не удалось опубликовать отзыв. Попробуй позже.")
    except Exception:
        # A timeout may happen after Telegram accepted the message. Keep the
        # review and do not send a duplicate on retry.
        logging.exception("Uncertain Telegram review delivery for order %s",oid)
        with db() as c:
            c.execute("UPDATE order_reviews SET publication_state='uncertain' WHERE id=?",(cur.lastrowid,))
        return False
    with db() as c:
        c.execute("UPDATE order_reviews SET publication_state='published' WHERE id=?",(cur.lastrowid,))
    return True

@dp.callback_query(F.data.startswith("review_skip:"))
async def polling_review_skip(q):
    try: oid=int(q.data.split(":",1)[1]); pending=REVIEW_INPUT.get(q.from_user.id)
    except (ValueError,IndexError): return await q.answer("Ошибка.",show_alert=True)
    if not pending or pending[0]!=oid: return await q.answer("Сначала выбери оценку.",show_alert=True)
    try:
        published=await publish_polling_review(q.from_user,oid,pending[1],"")
        REVIEW_INPUT.pop(q.from_user.id,None)
        await q.message.answer("✅ Спасибо! Отзыв опубликован." if published else "Отзыв сохранён, но публикация пока не подтверждена.")
    except Exception as exc:
        logging.exception("Could not publish polling review")
        await q.message.answer(str(exc) if isinstance(exc,ValueError) else "Не удалось отправить отзыв. Попробуй позже.")
    await q.answer()

@dp.callback_query(F.data=="myorders")
async def polling_my_orders(q):
    with db() as c:
        orders=c.execute("SELECT id,status,total,created_at,updated_at,email,delivery_method,recipient_username,express_fee FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 20",(q.from_user.id,)).fetchall()
    labels={"new":"Новый","processing":"В работе","executing":"Выполняется","completed":"Выполнен","cancelled":"Отменён"}
    text="📦 <b>Мои покупки</b>\n"+"\n".join(f"#{o['id']} · {labels.get(o['status'],o['status'])} · {o['total']:.2f} ₽ · {o['created_at']}\n{html.escape(order_delivery(o)[:90])}" for o in orders) if orders else "📦 <b>Мои покупки</b>\nПокупок пока нет."
    buttons=[[InlineKeyboardButton(text=f"Отследить #{o['id']}"+(" · EXPRESS" if o["express_fee"] else ""),callback_data=f"track:{o['id']}")] for o in orders[:10]]
    buttons.append([InlineKeyboardButton(text="⬅️ Главное меню",callback_data="home")])
    await q.message.edit_text(text,reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode="HTML")
    await q.answer()

def order_tracking(uid,oid):
    with db() as c:
        o=c.execute("SELECT id,status,total,created_at,updated_at,email,delivery_method,recipient_username,express_fee FROM orders WHERE id=? AND user_id=?",(oid,uid)).fetchone()
        if not o:return None
        result=dict(o)
        result["items"]=[dict(r) for r in c.execute("SELECT title,quantity,line_total FROM order_items WHERE order_id=? ORDER BY id",(oid,))]
        result["events"]=[dict(r) for r in c.execute("SELECT status,created_at FROM order_status_events WHERE order_id=? ORDER BY created_at,CASE status WHEN 'new' THEN 0 WHEN 'processing' THEN 1 WHEN 'executing' THEN 2 ELSE 3 END",(oid,))]
    return result

@dp.callback_query(F.data.startswith("track:"))
async def polling_track_order(q):
    try:oid=int(q.data.split(":",1)[1])
    except ValueError:return await q.answer("Заказ не найден.",show_alert=True)
    o=order_tracking(q.from_user.id,oid)
    if not o:return await q.answer("Заказ не найден.",show_alert=True)
    text=f"<b>Заказ #{oid}</b>"+(" · MËPTB EXPRESS" if o["express_fee"] else "")+f"\n{ORDER_STATUS_LABELS.get(o['status'],o['status'])}\nИтого: {o['total']:.2f} ₽\n"
    text+="\n".join(f"• {ORDER_STATUS_LABELS.get(e['status'],e['status'])} — {e['created_at']} UTC" for e in o["events"])
    markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Обновить статус",callback_data=f"track:{oid}")],[InlineKeyboardButton(text="Назад",callback_data="myorders")]])
    try:await q.message.edit_text(text,reply_markup=markup,parse_mode="HTML")
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():raise
    await q.answer()

@dp.callback_query(F.data=="shop_status")
async def polling_shop_status(q):
    await q.message.answer(shop_status_text(),parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Главное меню",callback_data="home")]]))
    await q.answer()

@dp.callback_query(F.data=="product_request")
async def polling_product_request(q):
    touch(q.from_user);clear_input(q.from_user.id);PRODUCT_REQUEST_INPUT.add(q.from_user.id)
    await q.message.answer("Какой товар добавить в каталог? Напиши название и детали (до 500 символов). Не отправляй пароли или платёжные данные. /cancel — отменить.")
    await q.answer()

@dp.callback_query(F.data=="referrals")
async def polling_referrals(q):
    with db() as c:
        invited=c.execute("SELECT COUNT(*) FROM users WHERE referred_by=?",(q.from_user.id,)).fetchone()[0]
        earned=c.execute("SELECT COALESCE(SUM(amount),0) FROM referral_rewards WHERE referrer_id=?",(q.from_user.id,)).fetchone()[0]
        reward=float(c.execute("SELECT value FROM settings WHERE key='referral_reward_percent'").fetchone()[0])
    try:
        me=await bot.get_me();link=f"https://t.me/{me.username}?start=ref_{q.from_user.id}"
    except Exception:link="Ссылка временно недоступна."
    await q.message.edit_text(f"🎁 <b>Реферальная программа</b>\n\nТвоя ссылка:\n<code>{link}</code>\n\nПриглашено: {invited}\nНачислено: {float(earned):.2f} ₽\nНаграда: {reward:g}% от суммы первой выполненной покупки каждого приглашённого.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Главное меню",callback_data="home")]]),parse_mode="HTML")
    await q.answer()

@dp.callback_query(F.data=="balance")
async def polling_balance(q):
    with db() as c:
        ensure_user_row(c,q.from_user.id)
        row=c.execute("SELECT balance FROM users WHERE id=?",(q.from_user.id,)).fetchone()
        tx=c.execute("SELECT amount,description FROM balance_transactions WHERE user_id=? ORDER BY id DESC LIMIT 5",(q.from_user.id,)).fetchall()
    history="\n".join(f"• {html.escape(x['description'])}: {x['amount']:+.2f} ₽" for x in tx) or "Операций пока нет."
    await q.message.edit_text(f"💳 <b>Баланс:</b> {float(row['balance'] or 0):.2f} ₽\n\n<b>Последние операции</b>\n{history}",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Пополнить баланс",callback_data="topup_start",style="success")],[InlineKeyboardButton(text="⬅️ Назад",callback_data="home")]]),parse_mode="HTML")
    await q.answer()

TOPUP_INPUT=set()
DUCKGO_INPUT=set()
POLL_RECIPIENT_INPUT={}
POLL_RECIPIENT_CONFIRM={}
POLL_QUANTITY_INPUT={}
POLL_CHECKOUT_QUOTES={}

def normalize_recipient(method,value):
    if not isinstance(value,str):
        raise ValueError("Укажи получателя заказа.")
    value=value.strip()
    if method=="email":
        local,sep,domain=value.rpartition("@")
        if (len(value)>254 or not sep or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._%+!-]{0,63}",local)
            or ".." in local or local.endswith(".") or not re.fullmatch(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}",domain)):
            raise ValueError("Укажи корректную почту, например player@example.com.")
        return local+"@"+domain.lower()
    if method=="telegram":
        username=value.removeprefix("@")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}",username):
            raise ValueError("Укажи Telegram username, например @player123.")
        return "@"+username
    raise ValueError("Выбери способ доставки: почта или Telegram.")

@dp.callback_query(F.data=="topup_start")
async def polling_topup_start(q):
    clear_input(q.from_user.id)
    uid=q.from_user.id
    if duckgo_available(uid):
        buttons=[[InlineKeyboardButton(text="⚡ СБП №1"+(" (тест)" if DUCKGO_MODE=="test" else ""),callback_data="duckgo_start",style="success")],
                 [InlineKeyboardButton(text="Заявка администратору",callback_data="manual_topup")],
                 [InlineKeyboardButton(text="СБП №1 · Мои счета",callback_data="duckgo_list")],
                 [InlineKeyboardButton(text="Назад",callback_data="home")]]
        await q.message.answer("💳 Выбери способ пополнения:",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    else:
        TOPUP_INPUT.add(uid)
        await q.message.answer("💳 Введи сумму пополнения в рублях (от 10 до 100 000).")
    await q.answer()

@dp.callback_query(F.data=="manual_topup")
async def polling_manual_topup(q):
    clear_input(q.from_user.id)
    TOPUP_INPUT.add(q.from_user.id)
    await q.message.answer("💳 Введи сумму пополнения в рублях (от 10 до 100 000). /cancel — отменить.")
    await q.answer()

@dp.callback_query(F.data=="duckgo_start")
async def polling_duckgo_start(q):
    uid=q.from_user.id
    if not duckgo_available(uid):return await q.answer("СБП №1 пока недоступен.",show_alert=True)
    clear_input(uid);DUCKGO_INPUT.add(uid)
    await q.message.answer("⚡ СБП №1"+(" · тестовый режим" if DUCKGO_MODE=="test" else "")+"\nВведи сумму от 10 до 100 000 ₽. /cancel — отменить.")
    await q.answer()

@dp.callback_query(F.data=="duckgo_list")
async def polling_duckgo_list(q):
    uid=q.from_user.id;clear_input(uid)
    with db() as c:
        rows=c.execute("SELECT * FROM duckgo_payments WHERE user_id=? AND hidden_at IS NULL ORDER BY created_at DESC,id DESC LIMIT 5",(uid,)).fetchall()
    text="⚡ СБП №1 · Последние счета"
    buttons=[]
    for row in rows:
        item=duckgo_public_payment(row,uid)
        status={"pending":"Ожидает оплаты","paid":"Оплачен","test_paid":"Тест подтверждён"}[row["status"]]
        text+=f"\n\n{item['amount']:.2f} ₽ · {status}"+(" · тест" if item["mode"]=="test" else "")+f"\n{item['created_at']}"
        if item.get("payment_url"):
            buttons.append([InlineKeyboardButton(text=f"Оплатить {item['amount']:.2f} ₽",url=item["payment_url"]),InlineKeyboardButton(text="Проверить",callback_data="duckgo_check:"+item["id"])])
    if not rows:text+="\nСчетов пока нет."
    buttons.append([InlineKeyboardButton(text="Назад",callback_data="topup_start")])
    await q.message.answer(text,reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons));await q.answer()

@dp.callback_query(F.data.startswith("duckgo_check:"))
async def polling_duckgo_check(q):
    oid=q.data.split(":",1)[1]
    with db() as c:
        row=c.execute("SELECT * FROM duckgo_payments WHERE id=? AND user_id=? AND hidden_at IS NULL",(oid,q.from_user.id)).fetchone()
    if not row:return await q.answer("Счёт не найден.",show_alert=True)
    status={"pending":"Ожидаем подтверждение платежа.","paid":"Оплачено, баланс пополнен.","test_paid":"Тест подтверждён. Баланс не изменён."}[row["status"]]
    await q.answer(status,show_alert=True)

@dp.message(F.text, lambda m: bool(m.from_user and m.chat.type=="private" and m.from_user.id in DUCKGO_INPUT))
async def polling_duckgo_amount(m):
    uid=m.from_user.id
    if m.text.startswith("/"):return
    if blocked(uid):
        clear_input(uid);return await m.answer("Доступ ограничен.")
    try:payment=create_duckgo_payment(uid,m.text)
    except DuckgoPaymentError as exc:return await m.answer(str(exc))
    clear_input(uid)
    keyboard=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚡ Оплатить через СБП №1",url=payment["payment_url"],style="success")],
        [InlineKeyboardButton(text="Проверить оплату",callback_data="duckgo_check:"+payment["id"])],
        [InlineKeyboardButton(text="Главное меню",callback_data="home")]])
    await m.answer(f"⚡ СБП №1\nСумма: {payment['amount']:.2f} ₽\n"+("ТЕСТ: реальный баланс не изменится.\n" if payment["mode"]=="test" else "")+"После подтверждения платёжной системой статус обновится автоматически.",reply_markup=keyboard)

@dp.callback_query(F.data.startswith("topup:"))
async def topup_decision(q):
    if not isadmin(q.from_user.id):
        return await q.answer("Недостаточно прав.",show_alert=True)
    try:
        _,action,rid=q.data.split(":",2)
        await process_topup_request(int(rid),action)
        await q.message.edit_reply_markup(reply_markup=None)
        await q.answer("Заявка принята." if action=="approve" else "Заявка отклонена.")
    except (ValueError,TypeError) as exc:
        await q.answer(str(exc),show_alert=True)

@dp.message(Command("approvetopup"))
async def approve_topup_command(m):
    if not isadmin(m.from_user.id):return
    parts=(m.text or "").split()
    if len(parts)!=2 or not parts[1].isdigit():return await m.answer("Формат: /approvetopup ID_заявки")
    try:
        await process_topup_request(int(parts[1]),"approve")
        await m.answer("✅ Заявка подтверждена, баланс пополнен.")
    except (ValueError,TypeError) as exc:await m.answer(str(exc))

@dp.message(Command("rejecttopup"))
async def reject_topup_command(m):
    if not isadmin(m.from_user.id):return
    parts=(m.text or "").split()
    if len(parts)!=2 or not parts[1].isdigit():return await m.answer("Формат: /rejecttopup ID_заявки")
    try:
        await process_topup_request(int(parts[1]),"reject")
        await m.answer("❌ Заявка отклонена.")
    except (ValueError,TypeError) as exc:await m.answer(str(exc))

@dp.message(Command("stats"))
async def stats_command(m):
    if not isadmin(m.from_user.id):return
    with db() as c:
        users=c.execute("SELECT COUNT(*) FROM users WHERE id!=?",(ADMIN,)).fetchone()[0]
        new_users=c.execute("SELECT COUNT(*) FROM users WHERE id!=? AND date(created_at)=date('now')",(ADMIN,)).fetchone()[0]
        repeat_buyers=c.execute("SELECT COUNT(*) FROM (SELECT user_id FROM orders WHERE status!='cancelled' GROUP BY user_id HAVING COUNT(*)>1)").fetchone()[0]
        orders=c.execute("SELECT COUNT(*) FROM orders WHERE status!='cancelled'").fetchone()[0]
        revenue=c.execute("SELECT COALESCE(SUM(total),0) FROM orders WHERE status!='cancelled'").fetchone()[0]
        completed=c.execute("SELECT COUNT(*) FROM orders WHERE status='completed'").fetchone()[0]
        cancelled=c.execute("SELECT COUNT(*) FROM orders WHERE status='cancelled'").fetchone()[0]
        rewards=c.execute("SELECT COALESCE(SUM(amount),0) FROM referral_rewards").fetchone()[0]
    await m.answer(f"📊 <b>Статистика MËPTB Shop</b>\nПользователи: {users} · Новые сегодня: {new_users}\nПовторные покупатели: {repeat_buyers}\nЗаказы (без отменённых): {orders}\nВыполнено: {completed}\nОтменено: {cancelled}\nОборот: {float(revenue):.2f} ₽\nРеферальные выплаты: {float(rewards):.2f} ₽",parse_mode="HTML")

@dp.message(Command("orderstatus"))
async def order_status_command(m):
    if not isadmin(m.from_user.id):return
    p=(m.text or "").split()
    if len(p)!=3 or not p[1].isdigit() or p[2] not in ("processing","executing","completed","cancelled"):
        return await m.answer("Формат: /orderstatus ID processing|executing|completed|cancelled")
    try:
        result=await change_order_status(int(p[1]),p[2])
        await m.answer("✅ Статус заказа обновлён."+ (f" Реферальная награда: {result['referral_reward']:.2f} ₽." if result.get("referral_reward") else ""))
    except ValueError as exc:await m.answer(str(exc))

@dp.message(Command("broadcast"))
async def broadcast_command(m):
    if not isadmin(m.from_user.id):return
    raw=(m.text or "").partition(" ")[2].strip()
    if not raw:return await m.answer("Формат: /broadcast текст | текст кнопки | HTTPS-ссылка | HTTPS-фото")
    parts=[x.strip() for x in raw.split("|",3)]
    message=parts[0];button_text=parts[1] if len(parts)>1 else "";button_url=parts[2] if len(parts)>2 else "";photo_url=parts[3] if len(parts)>3 else ""
    if not message or len(message)>4000:return await m.answer("Текст должен быть от 1 до 4000 символов.")
    if button_text and not button_url.startswith("https://"):return await m.answer("Для кнопки нужна HTTPS-ссылка.")
    if photo_url and not photo_url.startswith("https://"):return await m.answer("Ссылка на фото должна начинаться с https://.")
    with db() as c:
        bid=c.execute("INSERT INTO broadcasts(admin_id,message,status,photo_url,button_text,button_url) VALUES(?,?,'queued',?,?,?)",(m.from_user.id,message,photo_url,button_text,button_url)).lastrowid
    asyncio.create_task(run_broadcast(bid,message))
    await m.answer(f"📨 Рассылка #{bid} поставлена в очередь. Статус можно посмотреть в Mini App → Рассылка.")

@dp.message(Command("reply"))
async def reply(m):
    if not isadmin(m.from_user.id): return
    a=(m.text or "").split(maxsplit=2)
    if len(a)<3 or not a[1].isdigit():
        return await m.answer("Старый формат: /reply USER_ID текст. Удобнее отвечать через функцию «Ответить» на сообщении покупателя.")
    try:
        await bot.send_message(int(a[1]),"💬 Ответ поддержки:\n"+a[2])
        await m.answer("Ответ отправлен.")
    except Exception as e:
        await m.answer(f"Не удалось отправить ответ: {e}")

@dp.message(Command("closeticket"))
async def close_ticket(m):
    if not isadmin(m.from_user.id): return
    a=(m.text or "").split()
    if len(a)!=2 or not a[1].isdigit():
        return await m.answer("Формат: /closeticket USER_ID — закрыть обращение покупателя.")
    with db() as c:
        ids=[x[0] for x in c.execute("SELECT id FROM tickets WHERE user_id=? AND status='open'",(int(a[1]),)).fetchall()]
        c.execute("UPDATE tickets SET status='closed' WHERE user_id=? AND status='open'",(int(a[1]),))
        if ids:
            marks=",".join("?" for _ in ids)
            c.execute(f"DELETE FROM ticket_messages WHERE ticket_id IN ({marks})",ids)
    if ids:
        await bot.send_message(int(a[1]),"Обращение закрыто сотрудником магазина. Если нужна помощь снова — нажми «Поддержка» в меню.")
        await m.answer("Обращение закрыто.")
    else:
        await m.answer("У этого пользователя нет открытого обращения.")

def args(m):
    a=(m.text or "").split(maxsplit=1)
    return [x.strip() for x in a[1].split("|")] if len(a)>1 else []

async def show_admin_help(m, admin_id):
    if not isadmin(admin_id): return
    await m.answer("🛠 <b>Панель управления MËPTB Shop</b>\n\n<b>КАТАЛОГ И ТОВАРЫ</b>\n/list — показать ID каталогов, категорий и товаров.\n/addcatalog Название | 🎮 — создать новый каталог.\n/addcategory ID_каталога | Название | 📁 — добавить категорию внутрь каталога.\n/addproduct ID_категории | Название | цена | остаток | описание — добавить товар текстом. Обычно удобнее создавать товары в Mini App.\n/editcatalog ID | название | эмодзи — изменить каталог.\n/editcategory ID | название | эмодзи | ID каталога — изменить категорию.\n/editproduct ID | название | цена | остаток | описание — изменить товар. ~ — пропустить поле (и оставить старое значение).\n/productlimits ID мин макс комиссия — изменить лимиты и комиссию (0=без комиссии, 1=с комиссией, макс 0=без лимита).\n\nПорядок создания: /addcatalog → /list (узнать ID каталога) → /addcategory ID_каталога | Название → /list (узнать ID категории).\n/deleteproduct ID_товара — скрыть товар из магазина (не стирает его из базы).\n\n<b>ПОКУПАТЕЛИ</b>\n/ban ID_пользователя — закрыть пользователю доступ к магазину.\n/unban ID_пользователя — вернуть доступ.\n\n<b>ЦЕНЫ</b>\n/setcommission 0.90 — изменить комиссию в долларах.\n/setrate 90.50 — вручную задать USD/RUB до следующего успешного обновления от ЦБ.\n\n<b>ПОДДЕРЖКА</b>\nПокупатель нажимает «Поддержка» и пишет боту. Чтобы ответить, нажми «Ответить» на пересланном сообщении покупателя и отправь ответ.\n/closeticket ID_пользователя — закрыть обращение.\n/reply ID_пользователя текст — запасной способ отправить текстовый ответ.\n/stats — статистика магазина.\n/broadcast ТЕКСТ — рассылка всем пользователям.\n/orderstatus ID processing|executing|completed|cancelled — статус заказа.\n\nКоманды доступны только главному администратору (ADMIN_ID).",parse_mode="HTML")

@dp.message(Command("admin"))
async def admin_command(m):
    await show_admin_help(m,m.from_user.id)

@dp.callback_query(F.data=="admin")
async def panel(q):
    if not isadmin(q.from_user.id): return await q.answer("Нет доступа",show_alert=True)
    await show_admin_help(q.message,q.from_user.id)
    await q.answer()

@dp.message(Command("addcatalog"))
async def addcatalog(m):
    if not isadmin(m.from_user.id):
        return
    a=args(m)
    if not a:
        return await m.answer("Формат: /addcatalog Название | 🎮")
    try:
        with db() as c:
            c.execute("INSERT INTO catalogs(title,emoji) VALUES(?,?)",(a[0],a[1] if len(a)>1 else "🛍"))
        await m.answer("Каталог создан.")
    except sqlite3.IntegrityError:
        await m.answer("Такой каталог уже есть.")

@dp.message(Command("addcategory"))
async def addcategory(m):
    if not isadmin(m.from_user.id):
        return
    a=args(m)
    if len(a)<2 or not a[0].isdigit():
        return await m.answer("Формат: /addcategory ID | Название | эмодзи")
    try:
        with db() as c:
            c.execute("INSERT INTO categories(catalog_id,title,emoji) VALUES(?,?,?)",(int(a[0]),a[1],a[2] if len(a)>2 else "📁"))
        await m.answer("Категория создана.")
    except sqlite3.IntegrityError:
        await m.answer("Проверь ID каталога.")

@dp.message(Command("addproduct"))
async def addproduct(m):
    if not isadmin(m.from_user.id):
        return
    a=args(m)
    if len(a)<5 or not a[0].isdigit():
        return await m.answer("Формат: /addproduct ID_категории | Название | цена | остаток | описание [| мин | макс (0=без лимита) | комиссия (1/0)]")
    try:
        price=float(a[2].replace(",",".")); stock=strict_int(a[3],"Остаток")
        policy={}
        if len(a)>5:policy["min_quantity"]=a[5]
        if len(a)>6:policy["max_quantity"]=a[6]
        if len(a)>7:policy["commission_enabled"]=strict_int(a[7],"Комиссия")
        minimum,maximum,enabled=product_policy(policy)
        if not math.isfinite(price) or price<0 or stock<0:
            raise ValueError()
        with db() as c:
            c.execute("INSERT INTO products(category_id,title,price,stock,description,min_quantity,max_quantity,commission_enabled) VALUES(?,?,?,?,?,?,?,?)",(int(a[0]),a[1],money(price),stock,a[4],minimum,maximum,enabled))
        await m.answer("Товар добавлен в общий каталог.")
    except (ValueError,sqlite3.IntegrityError):
        await m.answer("Проверь поля и ID категории.")

async def polling_edit_record(m,editor,fields,usage):
    if not isadmin(m.from_user.id):return
    values=args(m)
    if len(values)<2 or len(values)>len(fields):return await m.answer(usage)
    try:
        body={fields[0]:values[0]}
        for key,value in zip(fields[1:],values[1:]):
            if not value or value=="~":continue
            if key=="commission_enabled":value=strict_int(value,"Комиссия")
            if key=="active":
                if value not in ("0","1"):raise ValueError("Видимость: 1 — показать, 0 — скрыть.")
                value=value=="1"
            if key=="description" and value=="-":value=""
            body[key]=value
        if len(body)<2:return await m.answer(usage)
        editor(body)
    except (ValueError,TypeError,OverflowError) as exc:return await m.answer(str(exc))
    await m.answer("✅ Изменения сохранены.")

@dp.message(Command("editcatalog"))
async def editcatalog(m):
    await polling_edit_record(m,edit_catalog_record,["catalog_id","title","emoji"],
        "Формат: /editcatalog ID | название | эмодзи. ~ — оставить поле без изменений.")

@dp.message(Command("editcategory"))
async def editcategory(m):
    await polling_edit_record(m,edit_category_record,["category_id","title","emoji","catalog_id"],
        "Формат: /editcategory ID | название | эмодзи | ID каталога. ~ — оставить поле без изменений.")

@dp.message(Command("editproduct"))
async def editproduct(m):
    await polling_edit_record(m,edit_product_record,["product_id","title","price","stock","description","category_id","min_quantity","max_quantity","commission_enabled","active"],
        "Формат: /editproduct ID | название (можно с эмодзи) | цена | остаток | описание | ID категории | мин. | макс. | комиссия (0/1) | видимость (0/1). ~ — оставить поле, - в описании — очистить.")

@dp.message(Command("productlimits"))
async def edit_product_limits(m):
    if not isadmin(m.from_user.id):return
    values=(m.text or "").split()
    if len(values)!=5:return await m.answer("Формат: /productlimits ID мин макс комиссия (макс 0 — без лимита, комиссия 0/1).")
    try:
        pid=strict_int(values[1],"ID")
        if not 0<pid<=2**63-1:raise ValueError("Некорректный ID товара.")
        minimum,maximum,enabled=product_policy({"min_quantity":values[2],"max_quantity":values[3],"commission_enabled":strict_int(values[4],"Комиссия")})
        with db() as c:
            cur=c.execute("UPDATE products SET min_quantity=?,max_quantity=?,commission_enabled=? WHERE id=?",(minimum,maximum,enabled,pid))
            found=cur.rowcount
    except ValueError as exc:return await m.answer(str(exc))
    await m.answer("Настройки сохранены." if found else "Товар не найден.")

@dp.message(Command("deleteproduct"))
async def deleteproduct(m):
    if not isadmin(m.from_user.id):
        return
    a=(m.text or "").split()
    if len(a)!=2 or not a[1].isdigit():
        return await m.answer("Формат: /deleteproduct ID")
    with db() as c:
        c.execute("UPDATE products SET active=0 WHERE id=?",(int(a[1]),))
    await m.answer("Товар скрыт.")

@dp.message(Command("ban"))
async def ban(m):
    if not isadmin(m.from_user.id):
        return
    a=(m.text or "").split()
    if len(a)!=2 or not a[1].isdigit():
        return await m.answer("Формат: /ban USER_ID")
    with db() as c:
        c.execute("INSERT INTO users(id,banned) VALUES(?,1) ON CONFLICT(id) DO UPDATE SET banned=1",(int(a[1]),))
    await m.answer("Пользователь заблокирован.")

@dp.message(Command("unban"))
async def unban(m):
    if not isadmin(m.from_user.id):
        return
    a=(m.text or "").split()
    if len(a)!=2 or not a[1].isdigit():
        return await m.answer("Формат: /unban USER_ID")
    with db() as c:
        c.execute("UPDATE users SET banned=0 WHERE id=?",(int(a[1]),))
    await m.answer("Пользователь разблокирован.")

@dp.message(Command("list"))
async def list_items(m):
    if not isadmin(m.from_user.id):
        return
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
    if not isadmin(m.from_user.id):
        return
    try:
        v=float((m.text or "").split()[1].replace(",",".")); assert math.isfinite(v) and v>0
    except Exception:
        return await m.answer("Формат: /setrate 84.45")
    with db() as c:
        c.execute("UPDATE settings SET value=? WHERE key='rate'",(str(v),))
        c.execute("UPDATE settings SET value=? WHERE key='rate_source'",("manual",))
        c.execute("UPDATE settings SET value=? WHERE key='rate_updated_at'",(datetime.now(timezone.utc).isoformat(),))
    await m.answer(f"Курс вручную установлен: {v:.4f} ₽ за USD. Автообновление заменит его при следующей успешной синхронизации.")

@dp.message(Command("setcommission"))
async def setfee(m):
    if not isadmin(m.from_user.id):
        return
    try:
        v=float((m.text or "").split()[1].replace(",",".")); assert math.isfinite(v) and v>=0
    except Exception:
        return await m.answer("Формат: /setcommission 0.90")
    with db() as c:
        c.execute("UPDATE settings SET value=? WHERE key='fee'",(str(v),))
    await m.answer(f"Комиссия установлена: {v:.2f} USD.")

@dp.message(F.text, lambda m: bool(m.from_user and m.chat.type=="private" and m.from_user.id in TOPUP_INPUT))
async def polling_topup_amount(m):
    if blocked(m.from_user.id):
        clear_input(m.from_user.id)
        return await m.answer("Доступ ограничен.")
    raw=(m.text or "").strip().replace(",", ".")
    try:
        amount=round(float(raw),2)
        if not math.isfinite(amount) or amount<10 or amount>100000:
            raise ValueError
    except (ValueError,TypeError):
        return await m.answer("❌ Введи сумму числом от 10 до 100 000 ₽. Например: 500")
    try:
        with db() as c:
            ensure_user_row(c,m.from_user.id)
            rid=c.execute("INSERT INTO topup_requests(user_id,amount) VALUES(?,?)",(m.from_user.id,amount)).lastrowid
    except Exception:
        logging.exception("Could not create polling top-up request")
        return await m.answer("Не удалось создать заявку из-за ошибки базы данных. Попробуй ещё раз или напиши в поддержку.")
    TOPUP_INPUT.discard(m.from_user.id)
    notified=False
    if ADMIN:
        uname="@"+m.from_user.username if m.from_user.username else "не указан"
        keyboard=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Принять",callback_data=f"topup:approve:{rid}",icon_custom_emoji_id="5213473832098084979"),InlineKeyboardButton(text="Отклонить",callback_data=f"topup:reject:{rid}")]])
        try:
            await bot.send_message(ADMIN,f"💳 Заявка на пополнение #{rid}\nПокупатель: {m.from_user.full_name}\nUsername: {uname}\nTelegram ID: {m.from_user.id}\nСумма: {amount:.2f} ₽",reply_markup=keyboard)
            notified=True
        except Exception:
            logging.exception("Could not notify admin about polling top-up request")
    if notified:
        return await m.answer(f"✅ Заявка #{rid} на {amount:.2f} ₽ отправлена администратору. Баланс пополнится после подтверждения.")
    return await m.answer(f"Заявка #{rid} на {amount:.2f} ₽ сохранена, но уведомление администратору не доставлено. Напиши в поддержку магазина.")

@dp.message()
async def support_messages(m):
    if not m.from_user or m.chat.type!="private":
        return
    if blocked(m.from_user.id):
        clear_input(m.from_user.id)
        return
    uid=m.from_user.id
    if uid in PRODUCT_REQUEST_INPUT:
        if not m.text or m.text.startswith("/"):return
        try:rid=create_product_request(uid,m.text)
        except ValueError as exc:return await m.answer(str(exc))
        clear_input(uid)
        await notify_product_request(uid,rid,m.text.strip())
        return await m.answer(f"Запрос #{rid} отправлен. Это не заказ и не требует оплаты.",reply_markup=kb(uid))
    if uid in POLL_QUANTITY_INPUT:
        if not m.text or m.text.startswith("/"):return
        pid=POLL_QUANTITY_INPUT[uid]
        try:
            qty=strict_int(m.text,"Количество")
            if qty<1:raise ValueError("Укажи положительное количество.")
            update_polling_cart(uid,pid,quantity=qty)
        except ValueError as exc:return await m.answer(str(exc)+" /cancel — отменить.")
        clear_input(uid)
        text,markup=polling_cart_content(uid)
        return await m.answer(text,reply_markup=markup,parse_mode="HTML")
    if m.from_user.id in REVIEW_INPUT and m.text:
        oid,rating=REVIEW_INPUT[m.from_user.id]
        try:
            published=await publish_polling_review(m.from_user,oid,rating,m.text)
            REVIEW_INPUT.pop(m.from_user.id,None)
            return await m.answer("✅ Спасибо! Отзыв опубликован." if published else "Отзыв сохранён, но публикация пока не подтверждена.")
        except Exception as exc:
            logging.exception("Could not publish polling review")
            REVIEW_INPUT.pop(m.from_user.id,None)
            return await m.answer(str(exc) if isinstance(exc,ValueError) else "Не удалось отправить отзыв. Попробуй позже.")
    if uid in POLL_RECIPIENT_INPUT:
        if not m.text or m.text.startswith("/"):return
        method=POLL_RECIPIENT_INPUT[uid]
        quote=POLL_CHECKOUT_QUOTES.get(uid)
        if not quote:
            clear_input(uid)
            return await m.answer("Открой корзину и начни оформление заново.")
        try:recipient=normalize_recipient(method,m.text)
        except ValueError as exc:return await m.answer(str(exc)+" /cancel — отменить.")
        POLL_RECIPIENT_INPUT.pop(uid,None)
        nonce=uuid.uuid4().hex[:12]
        POLL_RECIPIENT_CONFIRM[uid]=(method,recipient,nonce)
        return await m.answer(f"Проверь получателя перед оплатой:\n{delivery_label(method,recipient)}\nИтого: {quote[1]:.2f} ₽.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Оплатить с баланса",callback_data=f"pollpay:{nonce}")],
            [InlineKeyboardButton(text="Изменить получателя",callback_data=f"polldelivery:{method}:{quote[2]}")],
            [InlineKeyboardButton(text="Отмена",callback_data="pollcart")]]))
    if uid in POLL_RECIPIENT_CONFIRM and m.text and not m.text.startswith("/"):
        return await m.answer("Подтверди оплату кнопкой выше, измени получателя или отправь /cancel.")
    if isadmin(m.from_user.id):
        if not m.reply_to_message:
            return
        with db() as c:
            row=c.execute("SELECT t.user_id,t.id FROM ticket_messages tm JOIN tickets t ON t.id=tm.ticket_id WHERE tm.admin_message_id=? AND t.status='open'",(m.reply_to_message.message_id,)).fetchone()
        if not row:
            return
        try:
            await bot.copy_message(chat_id=row["user_id"],from_chat_id=m.chat.id,message_id=m.message_id)
            await m.reply("✅ Ответ отправлен покупателю.")
        except Exception:
            logging.exception("Could not send admin support reply")
            await m.reply("Не удалось отправить сообщение покупателю. Проверь, не заблокировал ли он бота.")
        return
    if m.text and m.text.startswith("/"):
        return
    touch(m.from_user)
    if blocked(m.from_user.id):
        return
    with db() as c:
        t=c.execute("SELECT id FROM tickets WHERE user_id=? AND status='open' ORDER BY id DESC LIMIT 1",(m.from_user.id,)).fetchone()
    if not t:
        return await m.answer("Чтобы написать сотруднику магазина, нажми кнопку «Поддержка» в главном меню.")
    if not ADMIN:
        return await m.answer("Поддержка временно недоступна. Попробуй позже.")
    try:
        header=await bot.send_message(ADMIN,f"📩 Обращение #{t[0]} · {m.from_user.full_name} · ID {m.from_user.id}")
        copied=await bot.copy_message(chat_id=ADMIN,from_chat_id=m.chat.id,message_id=m.message_id,reply_to_message_id=header.message_id)
        with db() as c:
            c.execute("INSERT OR IGNORE INTO ticket_messages(ticket_id,admin_message_id,user_message_id) VALUES(?,?,?)",(t[0],copied.message_id,m.message_id))
    except Exception:
        logging.exception("Could not forward support message")
        await m.answer("Не удалось доставить сообщение сотруднику. Попробуй ещё раз.")

def verify(raw):
    try:
        d=dict(parse_qsl(raw,keep_blank_values=True))
        h=d.pop("hash")
        stamp=int(d.get("auth_date","0"))
        if time.time()-stamp>86400 or stamp>time.time()+60:
            return None
        check="\n".join(f"{k}={v}" for k,v in sorted(d.items()))
        secret=hmac.new(b"WebAppData",TOKEN.encode(),hashlib.sha256).digest()
        expected=hmac.new(secret,check.encode(),hashlib.sha256).hexdigest()
        return d if hmac.compare_digest(expected,h) else None
    except Exception:
        return None

def website_digest(value):
    return hashlib.sha256(value.encode()).hexdigest()

async def api_website_login(req):
    if req.headers.get("Origin")!=WEBSITE_ORIGIN:
        return web.json_response({"message":"Недопустимый источник."},status=403)
    body=await req.json()
    code=str(body.get("code","")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{32}",code):
        return web.json_response({"message":"Неверный или просроченный код."},status=401)
    now=int(time.time())
    token=secrets.token_urlsafe(32)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row=c.execute("SELECT user_id FROM website_codes WHERE code_hash=? AND expires>?",(website_digest(code),now)).fetchone()
        if not row:
            return web.json_response({"message":"Неверный или просроченный код."},status=401)
        uid=row["user_id"]
        c.execute("DELETE FROM website_codes WHERE code_hash=?",(website_digest(code),))
        c.execute("DELETE FROM website_sessions WHERE expires<=?",(now,))
        c.execute("INSERT INTO website_sessions VALUES(?,?,?)",(website_digest(token),uid,now+43200))
    return web.json_response({"token":token,"expires":now+43200})

async def api_website_logout(req):
    token=req.headers.get("X-Shop-Session","")
    if token and req.headers.get("Origin")==WEBSITE_ORIGIN:
        with db() as c:c.execute("DELETE FROM website_sessions WHERE token_hash=?",(website_digest(token),))
    return web.json_response({"ok":True})

def verified_user(req):
    if "verified_uid" in req:return req["verified_uid"]
    token=req.headers.get("X-Shop-Session","")
    if token:
        if req.headers.get("Origin")!=WEBSITE_ORIGIN or not re.fullmatch(r"[A-Za-z0-9_-]{43}",token) or req.path.startswith("/api/admin/"):
            return None
        with db() as c:
            row=c.execute("SELECT user_id FROM website_sessions WHERE token_hash=? AND expires>?",(website_digest(token),int(time.time()))).fetchone()
        if row:
            req["verified_uid"]=row["user_id"]
            return row["user_id"]
        return None
    d=verify(req.headers.get("X-Telegram-Init-Data",""))
    if not d:
        return None
    try:
        u=json.loads(d["user"])
        uid=int(u["id"])
        if uid<=0:return None
        name=" ".join(str(u.get(k,"") or "") for k in ("first_name","last_name")).strip()
        with db() as c:
            c.execute("INSERT INTO users(id,username,name,created_at) VALUES(?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(id) DO UPDATE SET username=excluded.username,name=excluded.name",(uid,str(u.get("username","") or ""),name or "Покупатель"))
        req["verified_uid"]=uid
        return uid
    except (ValueError,TypeError,KeyError):
        return None

def ensure_user_row(c,uid):
    c.execute("INSERT OR IGNORE INTO users(id,username,name,created_at) VALUES(?,?,?,CURRENT_TIMESTAMP)",(uid,"","Покупатель"))

def db_user(uid):
    with db() as c:return c.execute("SELECT username,name FROM users WHERE id=?",(uid,)).fetchone()

class DuckgoPaymentError(ValueError):
    def __init__(self,message,status=400):
        super().__init__(message)
        self.status=status

def duckgo_credentials_ready():
    return (re.fullmatch(r"[0-9]{1,20}",DUCKGO_MERCHANT_ID or "") is not None
            and bool(DUCKGO_SECRET_1 and DUCKGO_SECRET_2)
            and DUCKGO_SECRET_1!=DUCKGO_SECRET_2)

def duckgo_checkout_ready():
    if not duckgo_credentials_ready() or DUCKGO_MODE not in ("test","live"):
        return False
    try:
        u=urlsplit(DUCKGO_PAYMENT_URL)
        host=u.hostname or ""
        return bool(u.scheme=="https" and (host=="pay.fk.money" or host.endswith(".duckgo.io"))
                    and u.port in (None,443) and not u.username and not u.password and not u.query and not u.fragment
                    and re.fullmatch(r"[0-9]{1,10}",DUCKGO_SBP_METHOD))
    except ValueError:return False

def duckgo_available(uid):
    return bool(DUCKGO_ENABLED and duckgo_checkout_ready() and (DUCKGO_MODE=="live" or isadmin(uid)))

def amount_kopecks(value):
    # Reject NaN, exponents, sub-kopeck values, bools, and out-of-range amounts.
    raw=str(value).strip().replace(",",".")
    if not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,2})?",raw):
        raise DuckgoPaymentError("Введи сумму от 10 до 100 000 ₽, до двух знаков после запятой.")
    k=int(Decimal(raw)*100)
    if not 1000<=k<=10000000:
        raise DuckgoPaymentError("Сумма пополнения должна быть от 10 до 100 000 ₽.")
    return k

def kopecks_text(k):
    return f"{k//100}.{k%100:02d}"

def duckgo_md5(*parts):
    # Required by the provider SCI protocol; never use this hash to store passwords.
    return hashlib.md5(":".join(str(x) for x in parts).encode("utf-8")).hexdigest()

def duckgo_link(payment):
    amount=kopecks_text(payment["amount_kopecks"])
    oid=payment["id"]
    merchant=payment["merchant_id"]
    signature=duckgo_md5(merchant,amount,DUCKGO_SECRET_1,"RUB",oid)
    return DUCKGO_PAYMENT_URL+"?"+urlencode({"m":merchant,"oa":amount,"currency":"RUB",
        "o":oid,"s":signature,"i":DUCKGO_SBP_METHOD,"lang":"ru"})

def duckgo_public_payment(row,uid=None):
    item={k:row[k] for k in ("id","status","mode","created_at","paid_at")}
    item["amount"]=row["amount_kopecks"]/100
    if (uid is not None and row["user_id"]==uid and row["status"]=="pending" and row["hidden_at"] is None
        and duckgo_available(uid) and row["merchant_id"]==DUCKGO_MERCHANT_ID and row["mode"]==DUCKGO_MODE):
        item["payment_url"]=duckgo_link(row)
    return item

def create_duckgo_payment(uid,value):
    if not duckgo_available(uid):
        raise DuckgoPaymentError("СБП №1 пока недоступен.",503)
    k=amount_kopecks(value)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        ensure_user_row(c,uid)
        if c.execute("SELECT banned FROM users WHERE id=?",(uid,)).fetchone()[0]:
            raise DuckgoPaymentError("Доступ ограничен.",403)
        # Reuse a recently created matching invoice on double-click/retry.
        row=c.execute("""SELECT * FROM duckgo_payments WHERE user_id=? AND merchant_id=? AND amount_kopecks=?
            AND mode=? AND status='pending' AND hidden_at IS NULL AND created_at>=datetime('now','-15 minutes')
            ORDER BY created_at DESC LIMIT 1""",(uid,DUCKGO_MERCHANT_ID,k,DUCKGO_MODE)).fetchone()
        if row is None:
            oid="sbp1_"+uuid.uuid4().hex
            c.execute("INSERT INTO duckgo_payments(id,user_id,merchant_id,amount_kopecks,mode) VALUES(?,?,?,?,?)",
                (oid,uid,DUCKGO_MERCHANT_ID,k,DUCKGO_MODE))
            row=c.execute("SELECT * FROM duckgo_payments WHERE id=?",(oid,)).fetchone()
        return duckgo_public_payment(row,uid)

def settle_duckgo_payment(fields):
    # Do not gate incoming settlement on DUCKGO_ENABLED: outstanding invoices must still settle.
    if not duckgo_credentials_ready():
        raise DuckgoPaymentError("Merchant not configured",503)
    required=("MERCHANT_ID","AMOUNT","MERCHANT_ORDER_ID","SIGN","intid")
    if any(not isinstance(fields.get(k),str) for k in required):
        raise DuckgoPaymentError("Invalid notification")
    merchant,raw,oid,sign,provider_id=(fields[k] for k in required)
    if (merchant!=DUCKGO_MERCHANT_ID or not re.fullmatch(r"sbp1_[0-9a-f]{32}",oid)
        or not re.fullmatch(r"[0-9]{1,32}",provider_id)
        or not re.fullmatch(r"[0-9a-fA-F]{32}",sign)):
        raise DuckgoPaymentError("Invalid notification",403)
    expected=duckgo_md5(merchant,raw,DUCKGO_SECRET_2,oid)
    if not hmac.compare_digest(expected,sign.lower()):
        raise DuckgoPaymentError("Invalid signature",403)
    # SCI signs the raw amount; validate separately with exact integer kopecks.
    if not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,8})?",raw):
        raise DuckgoPaymentError("Invalid amount")
    minor=Decimal(raw)*100
    if minor!=minor.to_integral_value() or not 1000<=minor<=10000000:
        raise DuckgoPaymentError("Invalid amount")
    k=int(minor)
    if fields.get("currency","RUB")!="RUB" or fields.get("CURRENCY","RUB")!="RUB":
        raise DuckgoPaymentError("Invalid currency")
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row=c.execute("SELECT * FROM duckgo_payments WHERE id=? AND merchant_id=?",(oid,merchant)).fetchone()
        if row is None:raise DuckgoPaymentError("Unknown invoice",404)
        if row["amount_kopecks"]!=k:raise DuckgoPaymentError("Amount mismatch",409)
        if row["status"]!="pending":
            if row["provider_id"]==provider_id:return None
            logging.warning("DuckGO duplicate charge requires reconciliation for %s",oid)
            raise DuckgoPaymentError("Invoice already settled with another transaction",409)
        if c.execute("SELECT 1 FROM duckgo_payments WHERE merchant_id=? AND provider_id=?",(merchant,provider_id)).fetchone():
            raise DuckgoPaymentError("Transaction already used",409)
        if row["mode"] not in ("test","live"):
            raise DuckgoPaymentError("Invalid invoice mode",409)
        # Never turn a test invoice into real funds. Also stop live credits while gateway is configured as test.
        if row["mode"]=="live" and DUCKGO_MODE!="live":
            raise DuckgoPaymentError("Live settlement paused; retry in live mode",503)
        user_id=row["user_id"]
        test=row["mode"]=="test"
        status="test_paid" if test else "paid"
        if not test:
            cur=c.execute("UPDATE users SET balance=ROUND(COALESCE(balance,0)+?,2) WHERE id=?",(k/100,user_id))
            if cur.rowcount!=1:raise DuckgoPaymentError("Account missing; contact merchant",409)
            c.execute("INSERT INTO balance_transactions(user_id,amount,type,description) VALUES(?,?,'topup',?)",
                (user_id,k/100,f"Пополнение {DUCKGO_LABEL} ({oid})"))
        c.execute("UPDATE duckgo_payments SET status=?,provider_id=?,paid_at=CURRENT_TIMESTAMP WHERE id=?",
            (status,provider_id,oid))
    return {"id":oid,"uid":user_id,"amount":k/100,"test":test}

async def api_duckgo_create(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    try:
        body=await req.json()
        return web.json_response({"ok":True,**create_duckgo_payment(uid,body.get("amount"))})
    except DuckgoPaymentError as exc:return web.json_response({"message":str(exc)},status=exc.status)

async def api_duckgo_hide_test(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    try:
        body=await req.json()
        oid=body.get("id") if isinstance(body,dict) else None
        if not isinstance(oid,str) or not re.fullmatch(r"sbp1_[0-9a-f]{32}",oid):
            return web.json_response({"message":"Некорректный счёт."},status=400)
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            row=c.execute("SELECT mode FROM duckgo_payments WHERE id=? AND user_id=?",(oid,uid)).fetchone()
            if row is None:return web.json_response({"message":"Счёт не найден."},status=404)
            if row["mode"]!="test":return web.json_response({"message":"Реальный счёт нельзя скрыть."},status=409)
            c.execute("UPDATE duckgo_payments SET hidden_at=COALESCE(hidden_at,CURRENT_TIMESTAMP) WHERE id=?",(oid,))
        return web.json_response({"ok":True})
    except (ValueError,TypeError):return web.json_response({"message":"Некорректный запрос."},status=400)

async def api_duckgo_webhook(req):
    if req.content_length is not None and req.content_length>16384:
        return web.Response(text="Request too large",status=413)
    if req.content_type not in ("application/x-www-form-urlencoded","multipart/form-data"):
        return web.Response(text="Expected form data",status=415)
    try:
        data=await req.post()
        if any(len(data.getall(key))!=1 for key in data):
            raise DuckgoPaymentError("Duplicate fields")
        result=settle_duckgo_payment(data)
    except DuckgoPaymentError as exc:return web.Response(text=str(exc),status=exc.status)
    except (ValueError,TypeError):return web.Response(text="Invalid notification",status=400)
    # SQLite transaction committed before acknowledging. Notifications cannot delay the webhook.
    if result is not None:
        asyncio.create_task(notify_duckgo_payment(result))
    return web.Response(text="YES",content_type="text/plain")

async def notify_duckgo_payment(result):
    oid=result["id"];amount=result["amount"];uid=result["uid"]
    buyer_text=(f"🧪 Тестовый платёж {DUCKGO_LABEL} на {amount:.2f} ₽ подтверждён. Реальный баланс не изменён."
        if result["test"] else f"✅ Баланс пополнен через {DUCKGO_LABEL} на {amount:.2f} ₽.")
    admin_text=f"{buyer_text}\nПользователь: {uid}\nСчёт: {oid}"
    targets={uid:buyer_text}
    if ADMIN:targets[ADMIN]=admin_text
    for target,msg in targets.items():
        try:await bot.send_message(target,msg)
        except Exception:logging.warning("DuckGO payment notification failed for %s",oid)

async def api_duckgo_health(req):
    return web.Response(text="DuckGO notification endpoint (POST)",content_type="text/plain")

async def api_profile_privacy(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    try:
        body=await req.json()
        public=body.get("public") if isinstance(body,dict) else None
        if type(public) is not bool:raise ValueError("Выбери публичный или приватный профиль.")
        with db() as c:
            c.execute("UPDATE users SET leaderboard_public=? WHERE id=?",(int(public),uid))
        return web.json_response({"ok":True,"leaderboard_public":public})
    except (ValueError,TypeError) as exc:
        return web.json_response({"message":str(exc)},status=400)

def leaderboard_rows(uid):
    with db() as c:
        return c.execute("""
            WITH totals AS (
                SELECT o.user_id,ROUND(SUM(o.total),2) AS spent,COUNT(*) AS orders_count
                FROM orders o JOIN users u ON u.id=o.user_id
                WHERE o.status='completed' AND COALESCE(u.banned,0)=0
                GROUP BY o.user_id HAVING ROUND(SUM(o.total),2)>0
            ), ranked AS (
                SELECT t.*,ROW_NUMBER() OVER(ORDER BY spent DESC,orders_count DESC,user_id ASC) AS position
                FROM totals t
            )
            SELECT r.*,u.name,u.username,u.leaderboard_public FROM ranked r
            JOIN users u ON u.id=r.user_id WHERE r.position<=50 OR r.user_id=?
            ORDER BY r.position
        """,(uid,)).fetchall()

def leaderboard_avatar_key(uid):
    return hmac.new(TOKEN.encode(),f"leader-avatar:{uid}".encode(),hashlib.sha256).hexdigest()[:32]

async def api_leaderboard(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    # Rank by completed orders only. Never include a private username or raw Telegram ID.
    entries=[];me=None
    for row in leaderboard_rows(uid):
        username=(row["username"] or "").strip().lstrip("@")
        label="@"+username if row["leaderboard_public"] and username else (row["name"] or "Покупатель").strip() or "Покупатель"
        item={"position":row["position"],"label":label,"spent":float(row["spent"]),
              "orders_count":row["orders_count"],"is_me":row["user_id"]==uid,
              "avatar_key":leaderboard_avatar_key(row["user_id"])}
        if item["is_me"]:me=item
        if item["position"]<=50:entries.append(item)
    return web.json_response({"leaders":entries,"me":me})

# Bound the number of simultaneous Telegram calls and the size of the short-lived in-memory cache.
LEADER_AVATAR_CACHE={}
LEADER_AVATAR_LIMIT=asyncio.Semaphore(4)

async def telegram_avatar_bytes(uid):
    try:
        async def load_photo():
            photos=await bot.get_user_profile_photos(user_id=uid,limit=1)
            if not photos.photos:return None
            candidates=[p for p in photos.photos[0] if not p.file_size or p.file_size<=1024*1024]
            if not candidates:return None
            photo=min(candidates,key=lambda p:abs(p.width-200))
            destination=io.BytesIO()
            await bot.download(photo.file_id,destination=destination,timeout=5)
            raw=destination.getvalue()
            if not raw or len(raw)>1024*1024:return None
            with Image.open(io.BytesIO(raw)) as im:
                im.thumbnail((200,200),Image.Resampling.LANCZOS)
                output=io.BytesIO();im.convert("RGB").save(output,format="WEBP",quality=82)
                return output.getvalue()
        return await asyncio.wait_for(load_photo(),timeout=8)
    except Exception:
        logging.info("Telegram profile photo unavailable")
        return None

async def api_profile_avatar(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    content=await telegram_avatar_bytes(uid)
    return web.Response(body=content,content_type="image/webp") if content else web.Response(status=404)

async def api_leaderboard_avatar(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    key=req.match_info["key"]
    if not re.fullmatch(r"[a-f0-9]{32}",key):return web.Response(status=404)
    target=next((r["user_id"] for r in leaderboard_rows(uid) if hmac.compare_digest(leaderboard_avatar_key(r["user_id"]),key)),None)
    if target is None:return web.Response(status=404)
    async with LEADER_AVATAR_LIMIT:
        now=time.monotonic();cached=LEADER_AVATAR_CACHE.get(key)
        if cached and cached[0]>now:content=cached[1]
        else:
            content=await telegram_avatar_bytes(target)
            if len(LEADER_AVATAR_CACHE)>=256:
                LEADER_AVATAR_CACHE.pop(next(iter(LEADER_AVATAR_CACHE)),None)
            LEADER_AVATAR_CACHE[key]=(time.monotonic()+(600 if content else 60),content)
    return web.Response(body=content,content_type="image/webp") if content else web.Response(status=404)

async def api_account(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    with db() as c:
        ensure_user_row(c,uid)
        user=c.execute("SELECT balance,name,username,leaderboard_public FROM users WHERE id=?",(uid,)).fetchone()
        orders=[dict(x) for x in c.execute("SELECT id,status,total,created_at,updated_at,email,delivery_method,recipient_username,express_fee FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 30",(uid,)).fetchall()]
        tx=[dict(x) for x in c.execute("SELECT id,amount,type,description,created_at FROM balance_transactions WHERE user_id=? ORDER BY id DESC LIMIT 50",(uid,)).fetchall()]
        topups=[dict(x) for x in c.execute("SELECT id,amount,status,created_at FROM topup_requests WHERE user_id=? ORDER BY id DESC LIMIT 20",(uid,)).fetchall()]
        duckgo=[duckgo_public_payment(x,uid) for x in c.execute("SELECT * FROM duckgo_payments WHERE user_id=? AND hidden_at IS NULL ORDER BY created_at DESC,id DESC LIMIT 20",(uid,))]
    return web.json_response({"balance":float(user["balance"] or 0),"name":user["name"] or "Покупатель","username":user["username"] or "",
        "leaderboard_public":bool(user["leaderboard_public"]),"orders":orders,"transactions":tx,"topups":topups,
        "duckgo_available":duckgo_available(uid),"duckgo_mode":DUCKGO_MODE if duckgo_available(uid) else None,"duckgo_payments":duckgo})

async def api_create_topup(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    if blocked(uid):return web.json_response({"message":"Доступ ограничен."},status=403)
    try:
        body=await req.json();amount=round(float(body.get("amount",0)),2)
        if not math.isfinite(amount) or amount<10 or amount>100000:raise ValueError("Сумма пополнения должна быть от 10 до 100 000 ₽.")
        with db() as c:
            ensure_user_row(c,uid)
            cur=c.execute("INSERT INTO topup_requests(user_id,amount) VALUES(?,?)",(uid,amount))
            rid=cur.lastrowid
        if ADMIN:
            try:
                keyboard=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Принять",callback_data=f"topup:approve:{rid}"),InlineKeyboardButton(text="❌ Отклонить",callback_data=f"topup:reject:{rid}")]])
                await bot.send_message(ADMIN,f"💳 Заявка на пополнение #{rid}\nПользователь: {uid}\nСумма: {amount:.2f} ₽",reply_markup=keyboard)
            except Exception:logging.exception("Top-up notification failed")
        return web.json_response({"ok":True,"request_id":rid,"message":"Заявка отправлена администратору. Баланс пополнится после подтверждения."})
    except (ValueError,TypeError) as e:return web.json_response({"message":str(e)},status=400)

async def api_cart(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    if blocked(uid):return web.json_response({"message":"Доступ ограничен."},status=403)
    if req.method=="GET":
        with db() as c:
            ensure_user_row(c,uid)
            rows=[dict(x) for x in c.execute("SELECT ci.product_id,ci.quantity FROM cart_items ci JOIN products p ON p.id=ci.product_id WHERE ci.user_id=? AND p.active=1 AND "+product_available_clause()+" ORDER BY ci.product_id",(uid,)).fetchall()]
            # Remove no-longer-available items from persisted cart so checkout cannot be blocked by invisible entries.
            c.execute("DELETE FROM cart_items WHERE user_id=? AND product_id NOT IN (SELECT id FROM products WHERE active=1 AND "+product_available_clause()+")",(uid,))
        return web.json_response({"items":rows})
    try:
        body=await req.json()
        quantities=cart_quantities(body.get("items"))
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            ensure_user_row(c,uid)
            for pid,qty in quantities.items():
                p=c.execute("SELECT * FROM products WHERE id=? AND active=1 AND "+product_available_clause(),(pid,)).fetchone()
                if not p:raise ValueError("Один из товаров больше недоступен.")
                validate_quantity(p,qty)
            c.execute("DELETE FROM cart_items WHERE user_id=?",(uid,))
            for pid,qty in quantities.items():
                c.execute("INSERT INTO cart_items(user_id,product_id,quantity,updated_at) VALUES(?,?,?,CURRENT_TIMESTAMP)",(uid,pid,qty))
        return web.json_response({"ok":True})
    except (ValueError,TypeError) as e:return web.json_response({"message":str(e)},status=400)

async def api_checkout(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    if blocked(uid):return web.json_response({"message":"Доступ ограничен."},status=403)
    try:
        body=await req.json()
        if not isinstance(body,dict):raise ValueError("Некорректные данные заказа.")
        method=body.get("delivery_method","email")
        if method not in ("email","telegram"):raise ValueError("Выбери способ доставки: почта или Telegram.")
        recipient=normalize_recipient(method,body.get("recipient_username" if method=="telegram" else "email",""))
        if ("expected_items" in body)!=("expected_total" in body) or ("expected_items" in body and (body["expected_items"] is None or body["expected_total"] is None)):
            raise ValueError("Обнови корзину перед оплатой.")
        oid,total,lines=checkout_order(uid,recipient,body.get("expected_items"),body.get("expected_total"),delivery_method=method,express=body.get("express",False))
        await notify_order(uid,oid,total,lines,recipient,method)
        return web.json_response({"ok":True,"order_id":oid,"total":total})
    except CartChangedError as e:return web.json_response({"message":str(e)},status=409)
    except (ValueError,TypeError) as e:return web.json_response({"message":str(e)},status=400)

async def api_favorites(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    if blocked(uid):return web.json_response({"message":"Доступ ограничен."},status=403)
    if req.method=="GET":
        with db() as c:
            fee=current_commission(c)
            rows=[priced_product(x,fee) for x in c.execute("SELECT p.* FROM favorites f JOIN products p ON p.id=f.product_id WHERE f.user_id=? AND p.active=1 AND "+product_available_clause()+" ORDER BY f.created_at DESC",(uid,)).fetchall()]
        return web.json_response({"items":rows})
    try:
        body=await req.json();pid=int(body.get("product_id",0));action=body.get("action","toggle")
        with db() as c:
            if action=="remove":
                c.execute("DELETE FROM favorites WHERE user_id=? AND product_id=?",(uid,pid))
            elif action in ("add","toggle"):
                p=c.execute("SELECT id FROM products WHERE id=? AND active=1 AND "+product_available_clause(),(pid,)).fetchone()
                if not p:raise ValueError("Товар недоступен.")
                c.execute("INSERT OR IGNORE INTO favorites(user_id,product_id) VALUES(?,?)",(uid,pid))
            else:raise ValueError("Неизвестное действие.")
        return web.json_response({"ok":True})
    except (ValueError,TypeError) as e:return web.json_response({"message":str(e)},status=400)

async def api_referrals(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    with db() as c:
        row=c.execute("SELECT COUNT(*) count FROM users WHERE referred_by=?",(uid,)).fetchone()
        buyers=c.execute("SELECT COUNT(DISTINCT r.invited_user_id) count FROM referral_rewards r WHERE r.referrer_id=?",(uid,)).fetchone()
        earned=c.execute("SELECT COALESCE(SUM(amount),0) total FROM referral_rewards WHERE referrer_id=?",(uid,)).fetchone()
        recent=[dict(x) for x in c.execute("SELECT amount,created_at FROM referral_rewards WHERE referrer_id=? ORDER BY id DESC LIMIT 20",(uid,)).fetchall()]
        cfg=c.execute("SELECT value FROM settings WHERE key='referral_reward_percent'").fetchone()
    try:
        me=await bot.get_me();link=f"https://t.me/{me.username}?start=ref_{uid}"
    except Exception:link=f"https://t.me/?start=ref_{uid}"
    return web.json_response({"link":link,"invited":row["count"],"buyers":buyers["count"],"earned":float(earned["total"] or 0),"reward_percent":float(cfg["value"] if cfg else 5),"history":recent})

async def api_admin_stats(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):return web.json_response({"message":"Недостаточно прав."},status=403)
    with db() as c:
        total=c.execute("SELECT COUNT(*) n,COALESCE(SUM(total),0) revenue FROM orders WHERE status!='cancelled'").fetchone()
        completed=c.execute("SELECT COUNT(*) n,COALESCE(SUM(total),0) revenue FROM orders WHERE status='completed'").fetchone()
        buyers=c.execute("SELECT COUNT(DISTINCT user_id) n FROM orders WHERE status!='cancelled'").fetchone()
        users=c.execute("SELECT COUNT(*) n FROM users WHERE id!=?",(ADMIN,)).fetchone()
        new_users_today=c.execute("SELECT COUNT(*) n FROM users WHERE id!=? AND date(created_at)=date('now')",(ADMIN,)).fetchone()
        new_users_30d=c.execute("SELECT COUNT(*) n FROM users WHERE id!=? AND created_at>=datetime('now','-30 days')",(ADMIN,)).fetchone()
        repeat_buyers=c.execute("SELECT COUNT(*) n FROM (SELECT user_id FROM orders WHERE status!='cancelled' GROUP BY user_id HAVING COUNT(*)>1)").fetchone()
        today=c.execute("SELECT COUNT(*) n,COALESCE(SUM(total),0) revenue FROM orders WHERE status!='cancelled' AND date(created_at)=date('now')").fetchone()
        month=c.execute("SELECT COUNT(*) n,COALESCE(SUM(total),0) revenue FROM orders WHERE status!='cancelled' AND created_at>=datetime('now','-30 days')").fetchone()
        popular=[dict(x) for x in c.execute("SELECT title,SUM(quantity) quantity,SUM(line_total) revenue FROM order_items oi JOIN orders o ON o.id=oi.order_id WHERE o.status!='cancelled' GROUP BY title ORDER BY quantity DESC LIMIT 10").fetchall()]
        recent=[dict(x) for x in c.execute("SELECT date(created_at) day,COUNT(*) orders,COALESCE(SUM(total),0) revenue FROM orders WHERE status!='cancelled' GROUP BY date(created_at) ORDER BY day DESC LIMIT 14").fetchall()]
        cancelled=c.execute("SELECT COUNT(*) n,COALESCE(SUM(total),0) amount FROM orders WHERE status='cancelled'").fetchone()
        referrals=c.execute("SELECT COUNT(*) n,COALESCE(SUM(amount),0) amount FROM referral_rewards").fetchone()
        referral_reward=float(c.execute("SELECT value FROM settings WHERE key='referral_reward_percent'").fetchone()[0])
    return web.json_response({"users":users["n"],"buyers":buyers["n"],"new_users_today":new_users_today["n"],"new_users_30d":new_users_30d["n"],"repeat_buyers":repeat_buyers["n"],"referral_reward_percent":referral_reward,"orders":total["n"],"revenue":float(total["revenue"] or 0),"completed_orders":completed["n"],"completed_revenue":float(completed["revenue"] or 0),"today":{"orders":today["n"],"revenue":float(today["revenue"] or 0)},"last30":{"orders":month["n"],"revenue":float(month["revenue"] or 0)},"cancelled":{"orders":cancelled["n"],"amount":float(cancelled["amount"] or 0)},"referrals":{"count":referrals["n"],"paid":float(referrals["amount"] or 0)},"popular":popular,"daily":recent})

async def api_admin_reset_stats(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):return web.json_response({"message":"Недостаточно прав."},status=403)
    try:
        body=await req.json()
        if body.get("confirm")!="RESET_USERS_AND_STATS":
            return web.json_response({"message":"Подтверждение не пройдено."},status=400)
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM broadcasts WHERE status IN ('queued','sending') LIMIT 1").fetchone():
                return web.json_response({"message":"Дождись завершения текущей рассылки перед сбросом."},status=409)
            if c.execute("SELECT 1 FROM duckgo_payments WHERE mode='live' AND status='pending' LIMIT 1").fetchone():
                return web.json_response({"message":"Есть незавершённые счета СБП №1. Сначала сверить их с платёжной системой."},status=409)
            # Hide old test invoices without deleting the payment audit log or breaking delayed callbacks.
            c.execute("UPDATE duckgo_payments SET hidden_at=CURRENT_TIMESTAMP WHERE mode='test' AND hidden_at IS NULL")
            # Do not delete the payment audit log: delayed callbacks must never recreate old credits.
            # Remove dependent/user activity data first; keep the product/catalog tables and files untouched.
            for table in ("ticket_messages","broadcast_logs","order_reviews","order_status_events","product_requests","order_items","balance_transactions","topup_requests","referral_rewards","orders","cart_items","polling_cart","favorites","tickets","broadcasts"):
                c.execute(f"DELETE FROM {table}")
            if ADMIN:
                c.execute("DELETE FROM users WHERE id!=?",(ADMIN,))
                c.execute("UPDATE users SET balance=0,banned=0,referred_by=NULL WHERE id=?",(ADMIN,))
                c.execute("INSERT OR IGNORE INTO users(id,username,name,banned,balance) VALUES(?, '', 'Главный администратор',0,0)",(ADMIN,))
            else:
                c.execute("DELETE FROM users")
            # Keep AUTOINCREMENT counters: old Telegram buttons must never refer to a new order/request.
        LEADER_AVATAR_CACHE.clear()
        for state in (TOPUP_INPUT,DUCKGO_INPUT,POLL_RECIPIENT_INPUT,POLL_RECIPIENT_CONFIRM,
                      POLL_QUANTITY_INPUT,POLL_CHECKOUT_QUOTES,REVIEW_INPUT,PRODUCT_REQUEST_INPUT):
            state.clear()
        return web.json_response({"ok":True,"message":"Пользователи и статистика очищены. Каталог и товары сохранены. Тестовые счета скрыты. Журнал платежей СБП сохранён для защиты от повторного зачисления."})
    except Exception:
        logging.exception("Could not reset shop statistics")
        return web.json_response({"message":"Не удалось очистить статистику."},status=500)

async def api_shop_operations(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    with db() as c:ops=shop_operations(c)
    return web.json_response(ops)

async def api_admin_operations(req):
    uid=verified_user(req)
    if not isadmin(uid):return web.json_response({"message":"Недостаточно прав."},status=403)
    try:
        body=await req.json()
        if not isinstance(body,dict):raise ValueError("Некорректные данные.")
        status=body.get("status");note=body.get("note","");enabled=body.get("express_enabled")
        fee=money(body.get("express_fee",0))
        if not isinstance(status,str) or status not in SHOP_STATUS_LABELS or not isinstance(note,str) or len(note)>200 or type(enabled) is not bool or not math.isfinite(fee) or not 0<=fee<=100000 or (enabled and fee<=0):
            raise ValueError("Проверь статус, описание и стоимость EXPRESS (платная услуга требует цену больше 0).")
        with db() as c:
            for key,value in (("shop_status",status),("shop_status_note",note.strip()),("express_enabled","1" if enabled else "0"),("express_fee",str(fee))):
                c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(key,value))
            ops=shop_operations(c)
        return web.json_response(ops)
    except (ValueError,TypeError,ArithmeticError) as exc:return web.json_response({"message":str(exc) or "Некорректные данные."},status=400)

async def api_track_order(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    try:oid=strict_int(req.match_info["id"],"Заказ")
    except ValueError:return web.json_response({"message":"Заказ не найден."},status=404)
    if not 0<oid<=2**63-1:return web.json_response({"message":"Заказ не найден."},status=404)
    order=order_tracking(uid,oid)
    return web.json_response(order) if order else web.json_response({"message":"Заказ не найден."},status=404)

def create_product_request(uid,description):
    if not isinstance(description,str) or not 3<=len(description.strip())<=500:raise ValueError("Опиши товар: от 3 до 500 символов.")
    description=description.strip()
    with db() as c:
        c.execute("BEGIN IMMEDIATE");ensure_user_row(c,uid)
        if c.execute("SELECT COUNT(*) FROM product_requests WHERE user_id=? AND created_at>=datetime('now','-1 day')",(uid,)).fetchone()[0]>=3:
            raise ValueError("Можно отправить не более 3 запросов за 24 часа.")
        if c.execute("SELECT 1 FROM product_requests WHERE user_id=? AND description=? COLLATE NOCASE AND status IN ('new','planned')",(uid,description)).fetchone():
            raise ValueError("Такой запрос уже отправлен.")
        return c.execute("INSERT INTO product_requests(user_id,description) VALUES(?,?)",(uid,description)).lastrowid

async def notify_product_request(uid,rid,description):
    if ADMIN:
        try:await bot.send_message(ADMIN,f"Запрос товара #{rid} от пользователя {uid}:\n{description}\nОтветь через админ-панель → Запросы.")
        except Exception:logging.warning("Product request notification failed")

async def api_product_requests(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    if req.method=="GET":
        with db() as c:rows=[dict(r) for r in c.execute("SELECT id,description,status,created_at,updated_at FROM product_requests WHERE user_id=? ORDER BY id DESC LIMIT 30",(uid,))]
        return web.json_response({"items":rows})
    try:
        body=await req.json()
        if not isinstance(body,dict):raise ValueError("Некорректные данные.")
        rid=create_product_request(uid,body.get("description"))
        await notify_product_request(uid,rid,body["description"].strip())
        return web.json_response({"ok":True,"id":rid})
    except (ValueError,TypeError) as exc:return web.json_response({"message":str(exc)},status=400)

async def api_admin_product_requests(req):
    uid=verified_user(req)
    if not isadmin(uid):return web.json_response({"message":"Недостаточно прав."},status=403)
    if req.method=="GET":
        with db() as c:rows=[dict(r) for r in c.execute("SELECT r.*,u.name,u.username FROM product_requests r JOIN users u ON u.id=r.user_id ORDER BY CASE r.status WHEN 'new' THEN 0 WHEN 'planned' THEN 1 ELSE 2 END,r.id DESC LIMIT 100")]
        return web.json_response({"items":rows})
    try:
        body=await req.json()
        if not isinstance(body,dict):raise ValueError("Некорректные данные.")
        rid=strict_int(body.get("id"),"Запрос");status=body.get("status")
        if status not in ("planned","closed"):raise ValueError("Некорректный статус.")
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            row=c.execute("SELECT user_id,status FROM product_requests WHERE id=?",(rid,)).fetchone()
            if not row:raise ValueError("Запрос не найден.")
            if row["status"]==status:return web.json_response({"ok":True})
            if row["status"]=="closed":raise ValueError("Запрос уже закрыт.")
            c.execute("UPDATE product_requests SET status=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",(status,rid))
        try:await bot.send_message(row["user_id"],f"Запрос товара #{rid}: {REQUEST_STATUS_LABELS[status]}.")
        except Exception:logging.warning("Product request update notification failed")
        return web.json_response({"ok":True})
    except (ValueError,TypeError,OverflowError) as exc:return web.json_response({"message":str(exc)},status=400)

async def api_admin_settings(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):return web.json_response({"message":"Недостаточно прав."},status=403)
    try:
        body=await req.json();reward=round(float(body.get("referral_reward_percent")),2)
        if not math.isfinite(reward) or reward<0 or reward>100:raise ValueError("Процент должен быть от 0 до 100.")
        with db() as c:c.execute("INSERT INTO settings(key,value) VALUES('referral_reward_percent',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(reward),))
        return web.json_response({"ok":True,"referral_reward_percent":reward})
    except (ValueError,TypeError) as e:return web.json_response({"message":str(e)},status=400)

async def run_broadcast(bid,message=None):
    with db() as c:
        job=c.execute("SELECT * FROM broadcasts WHERE id=?",(bid,)).fetchone()
        total=c.execute("SELECT COUNT(*) FROM users WHERE banned=0 AND id!=?",(ADMIN,)).fetchone()[0]
        ids=[x["id"] for x in c.execute("SELECT u.id FROM users u WHERE u.banned=0 AND u.id!=? AND NOT EXISTS(SELECT 1 FROM broadcast_logs l WHERE l.broadcast_id=? AND l.user_id=u.id) ORDER BY u.id",(ADMIN,bid)).fetchall()]
    if not job:return
    message=message or job["message"];photo=job["photo_url"] or "";button_text=job["button_text"] or "";button_url=job["button_url"] or ""
    markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=button_text[:40],url=button_url)]]) if button_text and button_url.startswith("https://") else None
    sent=int(job["sent"] or 0);failed=int(job["failed"] or 0)
    with db() as c:c.execute("UPDATE broadcasts SET status='sending',total=? WHERE id=?",(total,bid))
    for target in ids:
        try:
            if photo.startswith("https://"):
                await bot.send_photo(target,photo,caption=message[:1024],reply_markup=markup)
                if len(message)>1024:await bot.send_message(target,message[1024:],disable_web_page_preview=True)
            else:await bot.send_message(target,message,reply_markup=markup,disable_web_page_preview=True)
            sent+=1;status="sent";error=None
        except Exception as exc:
            failed+=1;status="failed";error=str(exc)[:300]
        with db() as c:
            c.execute("INSERT OR IGNORE INTO broadcast_logs(broadcast_id,user_id,status,error) VALUES(?,?,?,?)",(bid,target,status,error))
            c.execute("UPDATE broadcasts SET sent=?,failed=? WHERE id=?",(sent,failed,bid))
        await asyncio.sleep(0.06)
    with db() as c:c.execute("UPDATE broadcasts SET status='completed',finished_at=CURRENT_TIMESTAMP WHERE id=?",(bid,))

async def api_admin_broadcast(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):return web.json_response({"message":"Недостаточно прав."},status=403)
    try:
        body=await req.json();message=str(body.get("message","")).strip()
        photo=str(body.get("photo_url","")).strip();button_text=str(body.get("button_text","")).strip();button_url=str(body.get("button_url","")).strip()
        if not message or len(message)>4000:raise ValueError("Текст рассылки должен быть от 1 до 4000 символов.")
        if photo and not photo.startswith("https://"):raise ValueError("Ссылка на изображение должна начинаться с https://.")
        if button_text and (not button_url.startswith("https://") or len(button_text)>40):raise ValueError("Для кнопки укажи текст до 40 символов и HTTPS-ссылку.")
        if button_url and not button_text:raise ValueError("Укажи текст кнопки.")
        with db() as c:
            cur=c.execute("INSERT INTO broadcasts(admin_id,message,status,photo_url,button_text,button_url) VALUES(?,?,'queued',?,?,?)",(uid,message,photo,button_text,button_url));bid=cur.lastrowid
        asyncio.create_task(run_broadcast(bid,message))
        return web.json_response({"ok":True,"broadcast_id":bid})
    except (ValueError,TypeError) as e:return web.json_response({"message":str(e)},status=400)

async def api_admin_broadcasts(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):return web.json_response({"message":"Недостаточно прав."},status=403)
    with db() as c:rows=[dict(x) for x in c.execute("SELECT id,status,total,sent,failed,created_at,finished_at FROM broadcasts ORDER BY id DESC LIMIT 20").fetchall()]
    return web.json_response({"items":rows})

async def api_admin_orders(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):return web.json_response({"message":"Недостаточно прав."},status=403)
    with db() as c:
        orders=[]
        for o in c.execute("SELECT o.*,u.username,u.name FROM orders o LEFT JOIN users u ON u.id=o.user_id ORDER BY CASE WHEN o.status IN ('new','processing','executing') THEN 0 ELSE 1 END,CASE WHEN o.status IN ('new','processing','executing') AND o.express_fee>0 THEN 0 ELSE 1 END,CASE WHEN o.status IN ('new','processing','executing') THEN o.id ELSE -o.id END LIMIT 100").fetchall():
            d=dict(o);d["items"]=[dict(x) for x in c.execute("SELECT title,unit_price,quantity,line_total FROM order_items WHERE order_id=?",(o["id"],)).fetchall()];orders.append(d)
    return web.json_response({"orders":orders})

async def change_order_status(oid,status):
    if status not in ("processing","executing","completed","cancelled"):raise ValueError("Недопустимый статус.")
    reward_info=None
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        o=c.execute("SELECT * FROM orders WHERE id=?",(oid,)).fetchone()
        if not o:raise ValueError("Заказ не найден.")
        if o["status"] in ("completed","cancelled"):raise ValueError("Заказ уже закрыт.")
        allowed={"new":("processing","cancelled"),"processing":("executing","completed","cancelled"),"executing":("completed","cancelled")}
        if status not in allowed.get(o["status"],()):raise ValueError("Недопустимый переход статуса заказа.")
        if status=="cancelled":
            c.execute("UPDATE users SET balance=ROUND(balance+?,2) WHERE id=?",(o["total"],o["user_id"]))
            c.execute("INSERT INTO balance_transactions(user_id,amount,type,description,order_id) VALUES(?,?,'refund',?,?)",(o["user_id"],o["total"],f"Возврат за отменённый заказ #{oid}",oid))
            for x in c.execute("SELECT product_id,quantity FROM order_items WHERE order_id=?",(oid,)).fetchall():
                c.execute("UPDATE products SET stock=CASE WHEN stock=-1 THEN ? ELSE stock+? END WHERE id=? AND stock!=0",(x["quantity"],x["quantity"],x["product_id"]))
        c.execute("UPDATE orders SET status=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",(status,oid))
        c.execute("INSERT OR IGNORE INTO order_status_events(order_id,status) VALUES(?,?)",(oid,status))
        if status=="completed":
            invited=c.execute("SELECT referred_by FROM users WHERE id=?",(o["user_id"],)).fetchone()
            if (invited and invited["referred_by"]
                and not c.execute("SELECT 1 FROM referral_rewards WHERE invited_user_id=?",(o["user_id"],)).fetchone()
                and not c.execute("SELECT 1 FROM orders WHERE user_id=? AND status='completed' AND id!=?",(o["user_id"],oid)).fetchone()):
                setting=c.execute("SELECT value FROM settings WHERE key='referral_reward_percent'").fetchone()
                percent=Decimal(setting["value"] if setting else "5")
                reward=money(max(Decimal("0"),Decimal(str(o["total"]))-Decimal(str(o["express_fee"])))*percent/100)
                if reward>0 and invited["referred_by"]!=o["user_id"]:
                    c.execute("INSERT OR IGNORE INTO referral_rewards(referrer_id,invited_user_id,order_id,amount) VALUES(?,?,?,?)",(invited["referred_by"],o["user_id"],oid,reward))
                    if c.execute("SELECT changes()").fetchone()[0]==1:
                        c.execute("UPDATE users SET balance=ROUND(balance+?,2) WHERE id=?",(reward,invited["referred_by"]))
                        c.execute("INSERT INTO balance_transactions(user_id,amount,type,description,order_id) VALUES(?,?,'referral',?,?)",(invited["referred_by"],reward,f"Реферальная награда за первую выполненную покупку пользователя {o['user_id']}",oid))
                        reward_info=(invited["referred_by"],reward)
        user_id=o["user_id"]
    messages={"processing":f"Заказ #{oid} принят в работу.","executing":f"Заказ #{oid}: выполняем ваш заказ.","completed":f"Заказ #{oid} выполнен. Спасибо за покупку!","cancelled":f"Заказ #{oid} отменён, средства возвращены на баланс."}
    try:
        if status=="completed":
            await bot.send_message(user_id,messages[status],reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Оставить отзыв",callback_data=f"review:{oid}",icon_custom_emoji_id="5787190061644647815")]]))
        else:
            await bot.send_message(user_id,messages[status])
    except Exception:logging.exception("Could not notify customer about order status")
    if reward_info:
        try:await bot.send_message(reward_info[0],f"🎉 Твой реферал совершил первую выполненную покупку! На баланс начислено {reward_info[1]:.2f} ₽.")
        except Exception:logging.exception("Referral reward notification failed")
    return {"ok":True,"referral_reward":reward_info[1] if reward_info else 0}

async def api_admin_order_status(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):return web.json_response({"message":"Недостаточно прав."},status=403)
    try:
        body=await req.json();oid=int(body.get("order_id",0));status=str(body.get("status",""))
        result=await change_order_status(oid,status)
        return web.json_response(result)
    except (ValueError,TypeError) as e:return web.json_response({"message":str(e)},status=400)

async def api_admin_topups(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):return web.json_response({"message":"Недостаточно прав."},status=403)
    with db() as c:
        rows=[dict(x) for x in c.execute("SELECT t.*,u.username,u.name FROM topup_requests t LEFT JOIN users u ON u.id=t.user_id WHERE t.status='pending' ORDER BY t.id").fetchall()]
        duckgo=[dict(x) for x in c.execute("SELECT id,user_id,amount_kopecks,mode,status,provider_id,created_at,paid_at,hidden_at FROM duckgo_payments ORDER BY created_at DESC,id DESC LIMIT 100")]
    return web.json_response({"requests":rows,"duckgo_payments":duckgo})

async def api_admin_topup_action(req):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):return web.json_response({"message":"Недостаточно прав."},status=403)
    try:
        body=await req.json();rid=int(body.get("request_id",0));action=str(body.get("action",""))
        result=await process_topup_request(rid,action)
        return web.json_response({"ok":True,**result})
    except (ValueError,TypeError) as e:return web.json_response({"message":str(e)},status=400)

async def process_topup_request(rid,action):
    if action not in ("approve","reject"):raise ValueError("Недопустимое действие.")
    with db() as c:
        t=c.execute("SELECT * FROM topup_requests WHERE id=? AND status='pending'",(rid,)).fetchone()
        if not t:raise ValueError("Заявка уже обработана или не найдена.")
        status="approved" if action=="approve" else "rejected"
        cur=c.execute("UPDATE topup_requests SET status=?,processed_at=CURRENT_TIMESTAMP WHERE id=? AND status='pending'",(status,rid))
        if cur.rowcount!=1:raise ValueError("Заявка уже обработана.")
        if action=="approve":
            c.execute("UPDATE users SET balance=ROUND(balance+?,2) WHERE id=?",(t["amount"],t["user_id"]))
            c.execute("INSERT INTO balance_transactions(user_id,amount,type,description) VALUES(?,?,'topup',?)",(t["user_id"],t["amount"],f"Пополнение по заявке #{rid}"))
        user_id=t["user_id"];amount=float(t["amount"])
    try:
        await bot.send_message(user_id,f"Заявка на пополнение #{rid}: {'подтверждена, баланс пополнен' if action=='approve' else 'отклонена'}. Сумма: {amount:.2f} ₽.")
    except Exception:logging.exception("Could not notify customer about top-up")
    return {"request_id":rid,"status":status,"user_id":user_id,"amount":amount}

async def api_catalog(req):
    uid=verified_user(req)
    if uid is None and req.path!="/api/website/catalog":
        return web.json_response({"message":"Открой Mini App из Telegram."},status=401)
    if uid is not None and blocked(uid):
        return web.json_response({"message":"Доступ ограничен."},status=403)
    admin_view=uid is not None and isadmin(uid) and req.path!="/api/website/catalog" and not req.headers.get("X-Shop-Session")
    with db() as c:
        archive_unavailable_products(c)
        out=[]
        fee=current_commission(c)
        for x in c.execute("SELECT * FROM catalogs ORDER BY id").fetchall():
            z={"id":x["id"],"title":x["title"],"emoji":x["emoji"],"image_url":x["image_url"] or "","categories":[]}
            for y in c.execute("SELECT * FROM categories WHERE catalog_id=? ORDER BY id",(x["id"],)).fetchall():
                archive_unavailable_products(c)
                sql="SELECT id,title,description,price,stock,image_url,start_at,duration_seconds,expires_at,active,min_quantity,max_quantity,commission_enabled FROM products WHERE category_id=?"
                if not admin_view:sql+=" AND active=1 AND "+product_available_clause()
                sql+=" ORDER BY id"
                ps=[priced_product(p,fee) for p in c.execute(sql,(y["id"],)).fetchall()]
                z["categories"].append({"id":y["id"],"title":y["title"],"emoji":y["emoji"],"image_url":y["image_url"] or "","products":ps})
            out.append(z)
        st={r["key"]:r["value"] for r in c.execute("SELECT * FROM settings").fetchall()}
        operations=shop_operations(c)
    return web.json_response({"operations":operations,"catalogs":out,"is_admin":admin_view,"theme":{"welcome_text":st.get("welcome_text",""),"store_logo":st.get("store_logo",""),"store_banner":st.get("store_banner","")},"pricing":{"commission_usd":float(st["fee"]),"usd_rub_rate":float(st["rate"]),"rate_updated_at":st.get("rate_updated_at",""),"rate_date":st.get("rate_date",""),"rate_source":st.get("rate_source","CBR")}})

async def api_upload_product_image(req):
    uid=verified_user(req)
    if uid is None:
        return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):
        return web.json_response({"message":"Недостаточно прав."},status=403)
    reader=await req.multipart()
    field=await reader.next()
    if field is None or field.name!="image":
        return web.json_response({"message":"Прикрепи изображение."},status=400)
    raw=await field.read(decode=False)
    if len(raw)>MAX_IMAGE_SIZE:
        return web.json_response({"message":"Исходное изображение слишком большое (максимум 15 МБ)."},status=413)
    try:
        optimized=compress_image(raw)
    except ValueError as exc:
        return web.json_response({"message":str(exc)},status=400)
    filename=uuid.uuid4().hex+".webp"
    (IMAGE_DIR/filename).write_bytes(optimized)
    return web.json_response({"ok":True,"image_url":"/media/"+filename,"size":len(optimized)})

async def api_upload_store_asset(req):
    uid=verified_user(req)
    if uid is None:
        return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):
        return web.json_response({"message":"Недостаточно прав."},status=403)
    reader=await req.multipart()
    fields={}
    raw=None
    while True:
        field=await reader.next()
        if field is None: break
        if field.name=="image":
            raw=await field.read(decode=False)
        else:
            fields[field.name]=await field.text()
    if raw is None:
        return web.json_response({"message":"Прикрепи изображение."},status=400)
    if len(raw)>MAX_IMAGE_SIZE:
        return web.json_response({"message":"Исходное изображение слишком большое (максимум 15 МБ)."},status=413)
    try:
        optimized=compress_image(raw)
    except ValueError as exc:
        return web.json_response({"message":str(exc)},status=400)
    target=str(fields.get("target",""))
    entity_id=str(fields.get("id",""))
    filename=uuid.uuid4().hex+".webp"
    image_dir=IMAGE_DIR if target=="product" else ASSET_DIR
    image_dir.mkdir(parents=True,exist_ok=True)
    (image_dir/filename).write_bytes(optimized)
    image_url=("/media/" if target=="product" else "/media-assets/")+filename
    with db() as c:
        if target in ("logo","banner"):
            c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",("store_"+target,image_url))
        elif target in ("catalog","category","product") and entity_id.isdigit():
            table={"catalog":"catalogs","category":"categories","product":"products"}[target]
            cur=c.execute(f"UPDATE {table} SET image_url=? WHERE id=?",(image_url,int(entity_id)))
            if cur.rowcount==0:
                return web.json_response({"message":"Элемент не найден."},status=404)
        else:
            return web.json_response({"message":"Неизвестный тип изображения или ID."},status=400)
    return web.json_response({"ok":True,"image_url":image_url,"size":len(optimized)})

async def api_update_theme(req):
    uid=verified_user(req)
    if uid is None:
        return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):
        return web.json_response({"message":"Недостаточно прав."},status=403)
    try:
        body=await req.json()
        welcome=str(body.get("welcome_text","")).strip()
        if len(welcome)>500:
            return web.json_response({"message":"Текст приветствия — максимум 500 символов."},status=400)
        with db() as c:
            c.execute("INSERT INTO settings(key,value) VALUES('welcome_text',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(welcome,))
        return web.json_response({"ok":True})
    except Exception:
        return web.json_response({"message":"Не удалось сохранить оформление."},status=400)

async def api_create_catalog(req):
    uid=verified_user(req)
    if uid is None: return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid): return web.json_response({"message":"Недостаточно прав."},status=403)
    try:
        body=await req.json()
        title=str(body.get("title","")).strip()
        emoji=str(body.get("emoji","🎮")).strip() or "🎮"
        if not 1<=len(title)<=60: raise ValueError("Название каталога: от 1 до 60 символов.")
        if len(emoji)>16: raise ValueError("Слишком длинный значок.")
        with db() as c:
            cur=c.execute("INSERT INTO catalogs(title,emoji) VALUES(?,?)",(title,emoji))
            catalog_id=cur.lastrowid
        return web.json_response({"ok":True,"catalog_id":catalog_id})
    except sqlite3.IntegrityError:
        return web.json_response({"message":"Каталог с таким названием уже существует."},status=409)
    except (ValueError,TypeError) as exc:
        return web.json_response({"message":str(exc)},status=400)
    except Exception:
        logging.exception("Could not create catalog")
        return web.json_response({"message":"Не удалось создать каталог."},status=500)

async def api_create_category(req):
    uid=verified_user(req)
    if uid is None: return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid): return web.json_response({"message":"Недостаточно прав."},status=403)
    try:
        body=await req.json()
        catalog_id=int(body.get("catalog_id",0))
        title=str(body.get("title","")).strip()
        emoji=str(body.get("emoji","📁")).strip() or "📁"
        if not 1<=len(title)<=60: raise ValueError("Название категории: от 1 до 60 символов.")
        if len(emoji)>16: raise ValueError("Слишком длинный значок.")
        with db() as c:
            if not c.execute("SELECT id FROM catalogs WHERE id=?",(catalog_id,)).fetchone():
                return web.json_response({"message":"Сначала создай или выбери каталог."},status=400)
            cur=c.execute("INSERT INTO categories(catalog_id,title,emoji) VALUES(?,?,?)",(catalog_id,title,emoji))
            category_id=cur.lastrowid
        return web.json_response({"ok":True,"category_id":category_id})
    except (ValueError,TypeError) as exc:
        return web.json_response({"message":str(exc)},status=400)
    except Exception:
        logging.exception("Could not create category")
        return web.json_response({"message":"Не удалось создать категорию."},status=500)

class CatalogEditError(ValueError):
    def __init__(self,message,status=400):
        super().__init__(message)
        self.status=status

def positive_edit_id(value,label):
    ident=strict_int(value,label)
    if not 0<ident<=2**63-1:raise CatalogEditError(f"{label}: неверный ID.")
    return ident

def edit_catalog_record(body):
    catalog_id=positive_edit_id(body.get("catalog_id",0),"Каталог")
    try:
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            row=c.execute("SELECT * FROM catalogs WHERE id=?",(catalog_id,)).fetchone()
            if not row:raise CatalogEditError("Каталог не найден.",404)
            title=str(body.get("title",row["title"])).strip()
            emoji=str(body.get("emoji",row["emoji"] or "🎮")).strip() or "🎮"
            if not 1<=len(title)<=60:raise ValueError("Название каталога: от 1 до 60 символов.")
            if len(emoji)>16:raise ValueError("Слишком длинный значок.")
            c.execute("UPDATE catalogs SET title=?,emoji=? WHERE id=?",(title,emoji,catalog_id))
    except sqlite3.IntegrityError:raise CatalogEditError("Каталог с таким названием уже существует.",409)
    return {"ok":True,"catalog_id":catalog_id}

def edit_category_record(body):
    category_id=positive_edit_id(body.get("category_id",0),"Категория")
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row=c.execute("SELECT * FROM categories WHERE id=?",(category_id,)).fetchone()
        if not row:raise CatalogEditError("Категория не найдена.",404)
        catalog_id=positive_edit_id(body.get("catalog_id",row["catalog_id"]),"Каталог")
        title=str(body.get("title",row["title"])).strip()
        emoji=str(body.get("emoji",row["emoji"] or "📁")).strip() or "📁"
        if not 1<=len(title)<=60:raise ValueError("Название категории: от 1 до 60 символов.")
        if len(emoji)>16:raise ValueError("Слишком длинный значок.")
        if not c.execute("SELECT id FROM catalogs WHERE id=?",(catalog_id,)).fetchone():raise CatalogEditError("Каталог не найден.",404)
        c.execute("UPDATE categories SET catalog_id=?,title=?,emoji=? WHERE id=?",(catalog_id,title,emoji,category_id))
    return {"ok":True,"category_id":category_id}

def edit_product_record(body):
    product_id=positive_edit_id(body.get("product_id",0),"Товар")
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        existing=c.execute("SELECT * FROM products WHERE id=?",(product_id,)).fetchone()
        if not existing:raise CatalogEditError("Товар не найден.",404)
        category_id=positive_edit_id(body.get("category_id",existing["category_id"]),"Категория")
        title=str(body.get("title",existing["title"])).strip()
        description=str(body.get("description",existing["description"] or "")).strip()
        price=float(str(body.get("price",existing["price"])).replace(",","."))
        stock=strict_int(body.get("stock",existing["stock"]),"Остаток")
        if not 1<=len(title)<=100:raise ValueError("Название должно содержать от 1 до 100 символов.")
        if len(description)>1500:raise ValueError("Описание слишком длинное (максимум 1500 символов).")
        if not math.isfinite(price) or price<0:raise ValueError("Цена должна быть неотрицательным числом.")
        if not -1<=stock<=2**63-1:raise ValueError("Остаток должен быть -1 (нет в наличии), 0 (безлимит) или положительным числом.")
        active=body.get("active",bool(existing["active"]))
        if type(active) is not bool:raise ValueError("Некорректная видимость товара.")
        minimum,maximum,enabled=product_policy(body,existing)
        if not c.execute("SELECT id FROM categories WHERE id=?",(category_id,)).fetchone():raise CatalogEditError("Выбранная категория не найдена.",404)
        image_url=str(body.get("image_url",existing["image_url"] or "")).strip()
        if "image_url" in body and image_url and (len(image_url)>1000 or not (image_url.startswith("https://") or (image_url.startswith("/media/") and Path(image_url).name==image_url.removeprefix("/media/")))):
            raise ValueError("Некорректный адрес изображения.")
        c.execute("UPDATE products SET category_id=?,title=?,description=?,price=?,stock=?,image_url=?,min_quantity=?,max_quantity=?,commission_enabled=?,active=? WHERE id=?",
                  (category_id,title,description,money(price),stock,image_url,minimum,maximum,enabled,int(active),product_id))
    return {"ok":True,"product_id":product_id}

async def edit_catalog_api(req,editor):
    uid=verified_user(req)
    if uid is None:return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):return web.json_response({"message":"Недостаточно прав."},status=403)
    try:
        body=await req.json()
        if not isinstance(body,dict):raise ValueError("Некорректные данные.")
        return web.json_response(editor(body))
    except CatalogEditError as exc:return web.json_response({"message":str(exc)},status=exc.status)
    except (ValueError,TypeError,OverflowError) as exc:return web.json_response({"message":str(exc) or "Проверь введённые данные."},status=400)
    except Exception:
        logging.exception("Could not save edited catalog item")
        return web.json_response({"message":"Не удалось сохранить изменения."},status=500)

async def api_update_catalog(req):
    return await edit_catalog_api(req,edit_catalog_record)

async def api_update_category(req):
    return await edit_catalog_api(req,edit_category_record)

async def api_update_product(req):
    return await edit_catalog_api(req,edit_product_record)

async def api_create_product(req):
    uid=verified_user(req)
    if uid is None:
        return web.json_response({"message":"Не удалось проверить Telegram."},status=401)
    if not isadmin(uid):
        return web.json_response({"message":"Недостаточно прав."},status=403)
    try:
        body=await req.json()
        category_id=int(body.get("category_id",0))
        title=str(body.get("title","")).strip()
        description=str(body.get("description","")).strip()
        price=float(str(body.get("price","")).replace(",","."))
        stock=strict_int(body.get("stock",0),"Остаток")
        minimum,maximum,enabled=product_policy(body)
        image_url=str(body.get("image_url","")).strip()
        days=int(body.get("duration_days",0) or 0);hours=int(body.get("duration_hours",0) or 0);minutes=int(body.get("duration_minutes",0) or 0)
        if min(days,hours,minutes)<0 or days>3650 or hours>23 or minutes>59:raise ValueError("Проверь срок действия: дни до 3650, часы до 23, минуты до 59.")
        duration=days*86400+hours*3600+minutes*60
        start_raw=str(body.get("start_at","")).strip()
        if start_raw:
            try:start_dt=datetime.fromisoformat(start_raw).replace(tzinfo=ZoneInfo("Europe/Moscow"))
            except Exception:raise ValueError("Укажи корректную дату и время начала по Москве.")
            if start_dt<=datetime.now(ZoneInfo("Europe/Moscow")):start_dt=datetime.now(ZoneInfo("Europe/Moscow"))
            start_at=utc_sql(start_dt)
        else:
            start_dt=datetime.now(ZoneInfo("Europe/Moscow"));start_at=None
        expires_at=utc_sql(start_dt+timedelta(seconds=duration)) if duration else None
        if not 1<=len(title)<=100:
            raise ValueError("Название должно содержать от 1 до 100 символов.")
        if len(description)>1500:
            raise ValueError("Описание слишком длинное (максимум 1500 символов).")
        if not math.isfinite(price) or price<0:
            raise ValueError("Цена должна быть неотрицательным числом.")
        if stock<0:
            raise ValueError("Остаток не может быть отрицательным.")
        if image_url and (len(image_url)>1000 or not (image_url.startswith('https://') or (image_url.startswith('/media/') and Path(image_url).name==image_url.removeprefix('/media/')))):
            raise ValueError('Изображение должно быть загружено в магазин или иметь HTTPS-ссылку.')
        with db() as c:
            exists=c.execute("SELECT id FROM categories WHERE id=?",(category_id,)).fetchone()
            if not exists:
                return web.json_response({"message":"Выбранная категория не найдена."},status=400)
            cur=c.execute("INSERT INTO products(category_id,title,description,price,stock,image_url,start_at,duration_seconds,expires_at,min_quantity,max_quantity,commission_enabled) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(category_id,title,description,money(price),stock,image_url,start_at,duration,expires_at,minimum,maximum,enabled))
            product_id=cur.lastrowid
        return web.json_response({"ok":True,"product_id":product_id})
    except (ValueError,TypeError) as e:
        return web.json_response({"message":str(e) or "Проверь введённые данные."},status=400)
    except Exception:
        return web.json_response({"message":"Не удалось создать товар."},status=500)

async def refresh_cbr_rate():
    url="https://www.cbr.ru/scripts/XML_daily.asp"
    timeout=aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url,headers={"User-Agent":"MEPTB-Shop/0.2"}) as response:
            response.raise_for_status()
            raw=await response.read()
    root=ET.fromstring(raw.decode("windows-1251"))
    for item in root.findall("Valute"):
        if item.findtext("CharCode")=="USD":
            nominal=float(item.findtext("Nominal","1").replace(",","."))
            value=float(item.findtext("Value","0").replace(",","."))
            if nominal<=0 or value<=0:
                raise ValueError("CBR returned invalid USD rate")
            rate=value/nominal
            rate_date=root.attrib.get("Date","")
            with db() as c:
                c.execute("UPDATE settings SET value=? WHERE key='rate'",(str(rate),))
                c.execute("UPDATE settings SET value=? WHERE key='rate_updated_at'",(datetime.now(timezone.utc).isoformat(),))
                c.execute("UPDATE settings SET value=? WHERE key='rate_date'",(rate_date,))
                c.execute("UPDATE settings SET value=? WHERE key='rate_source'",("CBR",))
            logging.info("USD/RUB updated from CBR: %.4f, CBR date %s",rate,rate_date)
            return rate,rate_date
    raise ValueError("USD rate not found in CBR response")

async def rate_updater():
    while True:
        try:
            await refresh_cbr_rate()
        except Exception:
            logging.exception("Could not refresh USD/RUB rate; keeping last saved rate")
        await asyncio.sleep(RATE_REFRESH_SECONDS)

@web.middleware
async def no_cache(req,handler):
    try:
        if req.path.startswith("/api/"):
            uid=verified_user(req)
            if uid is not None and blocked(uid):
                return web.json_response({"message":"Доступ ограничен."},status=403)
            if req.method=="POST" and req.content_type=="application/json":
                try:
                    if not isinstance(await req.json(),dict):raise ValueError()
                except (ValueError,TypeError):
                    return web.json_response({"message":"Некорректные данные запроса."},status=400)
        response=await handler(req)
    except web.HTTPException:
        raise
    except Exception:
        logging.exception("Request failed: %s %s",req.method,req.path)
        response=web.json_response({"message":"Временная ошибка сервера. Попробуй ещё раз."},status=500)
    # Some hosts' MIME databases do not know WebP. Set it before FileResponse prepares headers.
    if isinstance(response,web.FileResponse) and req.path.lower().endswith(".webp"):
        response.content_type="image/webp"
    if req.path.startswith(("/media/","/media-assets/")):
        response.headers["Cache-Control"]="public, max-age=31536000, immutable"
    else:
        response.headers["Cache-Control"]="no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"]="no-cache"
        response.headers["Expires"]="0"
    return response

async def index_page(req):
    return web.FileResponse(BASE_DIR/"webapp"/"index.html",headers={"Cache-Control":"no-store, no-cache, must-revalidate, max-age=0","Pragma":"no-cache","Expires":"0"})

async def health(req):
    return web.json_response({"ok":True,"version":APP_VERSION})

@web.middleware
async def website_cors(req,handler):
    origin=req.headers.get("Origin","")
    if origin!=WEBSITE_ORIGIN or not req.path.startswith("/api/"):
        return await handler(req)
    if req.method=="OPTIONS":
        response=web.Response(status=204)
    else:
        response=await handler(req)
    response.headers["Access-Control-Allow-Origin"]=WEBSITE_ORIGIN
    response.headers["Access-Control-Allow-Methods"]="GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"]="Content-Type, X-Shop-Session, X-Telegram-Init-Data"
    response.headers["Vary"]="Origin"
    return response

def create_app():
    app=web.Application(client_max_size=MAX_IMAGE_SIZE+1024*1024,middlewares=[website_cors,no_cache])
    app.router.add_get("/api/website/catalog",api_catalog)
    app.router.add_post("/api/website/login",api_website_login)
    app.router.add_post("/api/website/logout",api_website_logout)
    app.router.add_route("OPTIONS","/api/{tail:.*}",lambda req: web.Response(status=403))
    app.router.add_get("/api/catalog",api_catalog)
    app.router.add_get("/api/shop/operations",api_shop_operations)
    app.router.add_post("/api/admin/operations",api_admin_operations)
    app.router.add_get("/api/orders/{id}/tracking",api_track_order)
    app.router.add_get("/api/product-requests",api_product_requests)
    app.router.add_post("/api/product-requests",api_product_requests)
    app.router.add_get("/api/admin/product-requests",api_admin_product_requests)
    app.router.add_post("/api/admin/product-requests",api_admin_product_requests)
    app.router.add_get("/api/account",api_account)
    app.router.add_get("/api/account/avatar",api_profile_avatar)
    app.router.add_post("/api/account/privacy",api_profile_privacy)
    app.router.add_get("/api/leaderboard",api_leaderboard)
    app.router.add_get("/api/leaderboard/avatar/{key}",api_leaderboard_avatar)
    app.router.add_get("/api/favorites",api_favorites)
    app.router.add_post("/api/favorites",api_favorites)
    app.router.add_get("/api/referrals",api_referrals)
    app.router.add_get("/api/admin/stats",api_admin_stats)
    app.router.add_post("/api/admin/reset-stats",api_admin_reset_stats)
    app.router.add_post("/api/admin/settings",api_admin_settings)
    app.router.add_post("/api/admin/broadcast",api_admin_broadcast)
    app.router.add_get("/api/admin/broadcasts",api_admin_broadcasts)
    app.router.add_post("/api/topups",api_create_topup)
    app.router.add_post("/api/payments/duckgo/create",api_duckgo_create)
    app.router.add_post("/api/payments/duckgo/hide-test",api_duckgo_hide_test)
    app.router.add_get("/api/payments/duckgo",api_duckgo_health)
    app.router.add_post("/api/payments/duckgo",api_duckgo_webhook)
    app.router.add_get("/api/cart",api_cart)
    app.router.add_post("/api/cart",api_cart)
    app.router.add_post("/api/checkout",api_checkout)
    app.router.add_get("/api/admin/orders",api_admin_orders)
    app.router.add_post("/api/admin/orders/status",api_admin_order_status)
    app.router.add_get("/api/admin/topups",api_admin_topups)
    app.router.add_post("/api/admin/topups/action",api_admin_topup_action)
    app.router.add_post("/api/admin/catalogs",api_create_catalog)
    app.router.add_post("/api/admin/categories",api_create_category)
    app.router.add_post("/api/admin/catalogs/update",api_update_catalog)
    app.router.add_post("/api/admin/categories/update",api_update_category)
    app.router.add_post("/api/admin/products",api_create_product)
    app.router.add_post("/api/admin/products/update",api_update_product)
    app.router.add_post("/api/admin/upload-image",api_upload_product_image)
    app.router.add_post("/api/admin/upload-asset",api_upload_store_asset)
    app.router.add_post("/api/admin/theme",api_update_theme)
    app.router.add_static("/media-assets/",str(ASSET_DIR.resolve()),show_index=False)
    app.router.add_static("/media/",str(IMAGE_DIR.resolve()),show_index=False)
    app.router.add_get("/health",health)
    app.router.add_get("/",index_page)
    app.router.add_static("/",str(BASE_DIR/"webapp"),show_index=True)
    return app

async def webserver():
    app=create_app()
    runner=web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner,"0.0.0.0",PORT).start()
    except Exception:
        await runner.cleanup()
        raise
    logging.info("Mini App web server started on 0.0.0.0:%s; version=%s; public URL=%s",PORT,APP_VERSION,URL)
    return runner

async def main():
    if not TOKEN:
        raise RuntimeError("Укажи BOT_TOKEN в .env")
    init()
    runner=await webserver()
    if URL.startswith("https://") and "YOUR-DOMAIN" not in URL:
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Открыть магазин",web_app=WebAppInfo(url=APP_URL)))
        except Exception:
            logging.exception("Could not configure Telegram Mini App menu button")
    else:
        logging.warning("WEBAPP_URL is not a public HTTPS URL: %r",URL)
    with db() as c:pending=[x["id"] for x in c.execute("SELECT id FROM broadcasts WHERE status IN ('queued','sending') ORDER BY id").fetchall()]
    for bid in pending:asyncio.create_task(run_broadcast(bid))
    rate_task=asyncio.create_task(rate_updater())
    expiry_task=asyncio.create_task(product_expiry_worker())
    try:
        await dp.start_polling(bot)
    finally:
        rate_task.cancel();expiry_task.cancel()
        await runner.cleanup()
        await bot.session.close()

if __name__=="__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
