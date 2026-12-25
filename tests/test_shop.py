"""Regression tests. Temporary SQLite only; no live Telegram requests."""
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

os.environ["BOT_TOKEN"]="123456:test-token"
os.environ["ADMIN_ID"]="999"
from aiohttp.test_utils import TestClient, TestServer
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
import main

def auth(uid):
    fields={"auth_date":str(int(time.time())),"user":json.dumps({"id":uid,"first_name":"Test <buyer>","username":"user"})}
    check="\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
    secret=hmac.new(b"WebAppData",main.TOKEN.encode(),hashlib.sha256).digest()
    fields["hash"]=hmac.new(secret,check.encode(),hashlib.sha256).hexdigest()
    return {"X-Telegram-Init-Data":urlencode(fields)}

class ShopTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base=Path(self.temp.name)
        self.paths=patch.multiple(main,DATA_DIR=base,DB_PATH=base/"shop.db",IMAGE_DIR=base/"media",ASSET_DIR=base/"assets")
        self.paths.start();self.addCleanup(self.paths.stop)
        self.send=AsyncMock()
        self.bot=patch.object(main,"bot",SimpleNamespace(send_message=self.send,get_me=AsyncMock(return_value=SimpleNamespace(username="test_bot"))))
        self.bot.start();self.addCleanup(self.bot.stop)
        main.init()
        with main.db() as c:
            catalog=c.execute("SELECT id FROM catalogs LIMIT 1").fetchone()[0]
            category=c.execute("INSERT INTO categories(catalog_id,title,emoji) VALUES(?,'Test','🎮')",(catalog,)).lastrowid
            self.pid=c.execute("INSERT INTO products(category_id,title,description,price,stock) VALUES(?,'A < B','test',12.35,2)",(category,)).lastrowid
            self.second=c.execute("INSERT INTO products(category_id,title,price,stock) VALUES(?,'Second',10,0)",(category,)).lastrowid
            c.execute("UPDATE settings SET value='1' WHERE key='fee'")
            c.execute("UPDATE settings SET value='2.34' WHERE key='rate'")
        self.client=TestClient(TestServer(main.create_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
    async def req(self,method,path,uid=42,body=None):
        opts={"headers":auth(uid)}
        if body is not None:opts["json"]=body
        r=await self.client.request(method,path,**opts)
        return r.status,await r.json()
    def balance(self,uid=42):
        with main.db() as c:return c.execute("SELECT balance FROM users WHERE id=?",(uid,)).fetchone()[0]
    async def cart(self,items,uid=42):
        return await self.req("POST","/api/cart",uid,{"items":items})
    async def buy(self,qty=2,uid=42):
        self.assertEqual((await self.cart([{"product_id":self.pid,"quantity":qty}],uid))[0],200)
        with main.db() as c:c.execute("UPDATE users SET balance=100 WHERE id=?",(uid,))
        status,result=await self.req("POST","/api/checkout",uid,{"email":"buyer@gmail.com"})
        self.assertEqual(status,200,result)
        return result
    async def test_auth_cart_and_invalid_payload(self):
        r=await self.client.get("/api/catalog");self.assertEqual(r.status,401)
        self.assertEqual((await self.cart([{"product_id":self.pid,"quantity":1}]))[0],200)
        self.assertEqual((await self.cart([None]))[0],400)
        self.assertEqual((await self.req("POST","/api/cart",body=[]))[0],400)
        self.assertEqual((await self.cart([{"product_id":self.pid,"quantity":99}]))[0],400)
        status,result=await self.req("GET","/api/cart")
        self.assertEqual(result["items"],[{"product_id":self.pid,"quantity":1}])
    async def test_checkout_and_cancel_restore_stock(self):
        order=await self.buy()
        self.assertEqual(order["total"],29.38)
        self.assertAlmostEqual(self.balance(),70.62)
        with main.db() as c:
            self.assertEqual(tuple(c.execute("SELECT stock,active FROM products WHERE id=?",(self.pid,)).fetchone()),(-1,1))
        self.assertEqual((await self.req("POST","/api/checkout",body={"email":"buyer@gmail.com"}))[0],400)
        self.assertEqual((await self.req("POST","/api/admin/orders/status",999,{"order_id":order["order_id"],"status":"cancelled"}))[0],200)
        self.assertEqual(self.balance(),100)
        self.assertEqual((await self.req("POST","/api/admin/orders/status",999,{"order_id":order["order_id"],"status":"cancelled"}))[0],400)
        with main.db() as c:
            self.assertEqual(tuple(c.execute("SELECT stock,active FROM products WHERE id=?",(self.pid,)).fetchone()),(2,1))
    async def test_polling_and_miniapp_share_cart(self):
        await self.cart([])
        main.add_polling_cart(42,self.pid)
        self.assertEqual((await self.req("GET","/api/cart"))[1]["items"],[{"product_id":self.pid,"quantity":1}])
        main.add_polling_cart(42,self.pid)
        with self.assertRaises(ValueError):main.add_polling_cart(42,self.pid)
        self.assertEqual(main.commission_rub("1","2.345"),2.35)
    async def test_insufficient_and_stale_cart_no_partial_order(self):
        await self.cart([{"product_id":self.pid,"quantity":1},{"product_id":self.second,"quantity":1}])
        self.assertEqual((await self.req("POST","/api/checkout",body={"email":"buyer@gmail.com"}))[0],400)
        with main.db() as c:
            c.execute("UPDATE users SET balance=100 WHERE id=42")
            c.execute("UPDATE products SET active=0 WHERE id=?",(self.pid,))
        self.assertEqual((await self.req("POST","/api/checkout",body={"email":"buyer@gmail.com"}))[0],400)
        self.assertEqual(self.balance(),100)
        with main.db() as c:self.assertEqual(c.execute("SELECT count(*) FROM orders").fetchone()[0],0)
        _,result=await self.req("GET","/api/cart")
        self.assertEqual(result["items"],[{"product_id":self.second,"quantity":1}])
    async def test_legacy_cart_not_resurrected(self):
        await self.cart([])
        with main.db() as c:
            c.execute("DELETE FROM settings WHERE key='shared_cart_migration_v2'")
            c.execute("INSERT INTO polling_cart(user_id,product_id,quantity) VALUES(42,?,1)",(self.pid,))
        main.init()
        self.assertEqual((await self.req("GET","/api/cart"))[1]["items"],[])
        with main.db() as c:self.assertEqual(c.execute("SELECT count(*) FROM polling_cart").fetchone()[0],0)
    async def test_review_definite_failure_and_reset(self):
        await self.cart([{"product_id":self.pid,"quantity":1},{"product_id":self.second,"quantity":1}])
        with main.db() as c:c.execute("UPDATE users SET balance=100 WHERE id=42")
        _,order=await self.req("POST","/api/checkout",body={"email":"buyer@gmail.com"})
        oid=order["order_id"]
        with main.db() as c:c.execute("UPDATE orders SET status='completed' WHERE id=?",(oid,))
        user=SimpleNamespace(id=42)
        self.send.side_effect=TelegramBadRequest(method=SendMessage(chat_id=1,text="x"),message="Bad Request")
        with self.assertRaises(ValueError):await main.publish_polling_review(user,oid,5,"Great <test>")
        self.send.side_effect=None
        self.assertTrue(await main.publish_polling_review(user,oid,5,"Great <test>"))
        message=self.send.call_args.args[1]
        self.assertIn("A &lt; B",message)
        self.assertIn("Second",message)
        self.assertEqual(message.count("Итого:"),1)
        self.assertIn("Great &lt;test&gt;",message)
        with self.assertRaises(ValueError):await main.publish_polling_review(user,oid,5,"duplicate")
        self.assertEqual((await self.req("POST","/api/admin/reset-stats",42,{"confirm":"RESET_USERS_AND_STATS"}))[0],403)
        self.assertEqual((await self.req("POST","/api/admin/reset-stats",999,{"confirm":"wrong"}))[0],400)
        self.assertEqual((await self.req("POST","/api/admin/reset-stats",999,{"confirm":"RESET_USERS_AND_STATS"}))[0],200)
        with main.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM order_reviews").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT count(*) FROM orders").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT count(*) FROM products").fetchone()[0],2)
    async def test_review_ambiguous_no_duplicate(self):
        order=await self.buy(1)
        oid=order["order_id"]
        with main.db() as c:c.execute("UPDATE orders SET status='completed' WHERE id=?",(oid,))
        user=SimpleNamespace(id=42)
        self.send.side_effect=TimeoutError()
        self.assertFalse(await main.publish_polling_review(user,oid,4,""))
        count=self.send.call_count
        with self.assertRaises(ValueError):await main.publish_polling_review(user,oid,4,"")
        self.assertEqual(self.send.call_count,count)
        with main.db() as c:self.assertEqual(c.execute("SELECT publication_state FROM order_reviews").fetchone()[0],"uncertain")
    async def test_ban_and_stock_visibility(self):
        await self.buy()
        _,admin=await self.req("GET","/api/catalog",999)
        self.assertIn(self.pid,[p["id"] for cat in admin["catalogs"] for sub in cat["categories"] for p in sub["products"]])
        _,buyer=await self.req("GET","/api/catalog",42)
        self.assertNotIn(self.pid,[p["id"] for cat in buyer["catalogs"] for sub in cat["categories"] for p in sub["products"]])
        with main.db() as c:c.execute("UPDATE users SET banned=1 WHERE id=42")
        for path in ["/api/catalog","/api/account","/api/cart","/api/favorites","/api/referrals"]:
            self.assertEqual((await self.req("GET",path))[0],403)
    async def test_topup_idempotency(self):
        status,topup=await self.req("POST","/api/topups",body={"amount":10.25})
        self.assertEqual(status,200)
        body={"request_id":topup["request_id"],"action":"approve"}
        self.assertEqual((await self.req("POST","/api/admin/topups/action",999,body))[0],200)
        self.assertEqual((await self.req("POST","/api/admin/topups/action",999,body))[0],400)
        self.assertEqual(self.balance(),10.25)
    def test_premium_emoji_no_nested_tags(self):
        out=main.premium_text("🛍️")
        self.assertEqual(out.count("<tg-emoji "),1)

if __name__=="__main__":unittest.main()
