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
    async def test_express_tracking_and_refund(self):
        items=[{"product_id":self.pid,"quantity":1}]
        await self.cart(items)
        with main.db() as c:c.execute("UPDATE users SET balance=100 WHERE id=42")
        config={"status":"open","note":"", "express_enabled":True,"express_fee":15}
        self.assertEqual((await self.req("POST","/api/admin/operations",42,config))[0],403)
        self.assertEqual((await self.req("POST","/api/admin/operations",999,config))[0],200)
        body={"email":"buyer@gmail.com","expected_items":items,"expected_total":29.69,"express":True}
        self.assertEqual((await self.req("POST","/api/checkout",body={**body,"expected_total":14.69}))[0],409)
        self.assertEqual(self.balance(),100)
        status,result=await self.req("POST","/api/checkout",body=body)
        self.assertEqual(status,200,result)
        self.assertEqual(self.balance(),70.31)
        oid=result["order_id"]
        path=f"/api/orders/{oid}/tracking"
        self.assertEqual((await self.req("GET",path,43))[0],404)
        self.assertEqual((await self.req("GET",path))[1]["express_fee"],15)
        await main.change_order_status(oid,"processing")
        await main.change_order_status(oid,"executing")
        await main.change_order_status(oid,"cancelled")
        self.assertEqual(self.balance(),100)
        self.assertEqual([x["status"] for x in (await self.req("GET",path))[1]["events"]],["new","processing","executing","cancelled"])
        with self.assertRaises(ValueError):await main.change_order_status(oid,"cancelled")
        self.assertEqual(self.balance(),100)

    async def test_closed_and_express_priority(self):
        normal=await self.buy(qty=1)
        await self.cart([{"product_id":self.pid,"quantity":1}])
        cfg={"status":"closed","note":"Перерыв","express_enabled":True,"express_fee":5}
        self.assertEqual((await self.req("POST","/api/admin/operations",999,cfg))[0],200)
        self.assertFalse((await self.req("GET","/api/shop/operations"))[1]["express_available"])
        self.assertEqual((await self.req("POST","/api/checkout",body={"email":"buyer@gmail.com"}))[0],409)
        cfg["status"]="busy"
        self.assertEqual((await self.req("POST","/api/admin/operations",999,cfg))[0],200)
        status,result=await self.req("POST","/api/checkout",body={"email":"buyer@gmail.com","express":True,"expected_items":[{"product_id":self.pid,"quantity":1}],"expected_total":19.69})
        self.assertEqual(status,200,result)
        orders=(await self.req("GET","/api/admin/orders",999))[1]["orders"]
        self.assertEqual([x["id"] for x in orders],[result["order_id"],normal["order_id"]])

    async def test_product_requests(self):
        path="/api/product-requests"
        self.assertEqual((await self.req("POST",path,body=[]))[0],400)
        status,result=await self.req("POST",path,body={"description":"New game credits"})
        self.assertEqual(status,200,result)
        rid=result["id"]
        self.assertEqual((await self.req("POST",path,body={"description":"New game credits"}))[0],400)
        self.assertEqual((await self.req("GET",path,43))[1]["items"],[])
        admin="/api/admin/product-requests"
        self.assertEqual((await self.req("GET",admin))[0],403)
        self.assertEqual((await self.req("POST",admin,999,{"id":rid,"status":"planned"}))[0],200)
        self.assertEqual((await self.req("GET",path))[1]["items"][0]["status"],"planned")
        self.assertEqual((await self.req("POST",admin,999,{"id":rid,"status":"closed"}))[0],200)
        for desc in ("Another game","Third game"):
            self.assertEqual((await self.req("POST",path,body={"description":desc}))[0],200)
        self.assertEqual((await self.req("POST",path,body={"description":"Fourth game"}))[0],400)

    async def test_web_server_health_and_nonblocking_boot(self):
        r=await self.client.get("/health")
        self.assertEqual(await r.json(),{"ok":True,"version":main.APP_VERSION})
        r=await self.client.get("/")
        source=await r.text()
        self.assertEqual(r.status,200)
        self.assertIn("no-store",r.headers["Cache-Control"])
        self.assertNotIn('<script src="https://telegram.org/js/telegram-web-app.js"></script>',source)
        self.assertIn('script.async=true',source)
        self.assertIn('retryBoot',source)
        self.assertIn('id="bootSplash"',source)
        self.assertIn('class="boot-rose"',source)
        self.assertIn('boot();',source)
        self.assertIn('/assets/sbp.webp',source)
        image=await self.client.get("/assets/sbp.webp")
        self.assertEqual(image.status,200)
        self.assertEqual(image.headers["Content-Type"],"image/webp")
        content=await image.read()
        self.assertEqual(content[:4],b"RIFF")
        self.assertEqual(content[8:12],b"WEBP")
        self.assertEqual(content,(main.BASE_DIR/"webapp/assets/sbp.webp").read_bytes())

    async def test_leaderboard_privacy_and_completed_orders_only(self):
        # The authenticated viewer exists; use distinct names and handles for other buyers.
        self.assertEqual((await self.req("GET","/api/account",42))[0],200)
        with main.db() as c:
            c.execute("INSERT INTO users(id,username,name,leaderboard_public) VALUES(43,'private_handle','Private Name',0),(44,'visible_handle','Public Name',1),(45,'','No Username',1),(46,'banned_handle','Blocked',1),(47,'other','Pending Only',1)")
            c.execute("UPDATE users SET banned=1 WHERE id=46")
            for uid,amount,status in [(42,80,"completed"),(43,100,"completed"),(43,20,"completed"),(44,150,"completed"),(45,90,"completed"),(46,900,"completed"),(47,999,"new"),(42,500,"cancelled")]:
                c.execute("INSERT INTO orders(user_id,total,status) VALUES(?,?,?)",(uid,amount,status))
            c.execute("INSERT INTO balance_transactions(user_id,amount,type,description) VALUES(42,1000,'topup','test')")
        response=await self.client.get("/api/leaderboard")
        self.assertEqual(response.status,401)
        status,result=await self.req("GET","/api/leaderboard")
        self.assertEqual(status,200)
        self.assertEqual([x["label"] for x in result["leaders"]],["@visible_handle","Private Name","No Username","Test <buyer>"])
        self.assertEqual([x["spent"] for x in result["leaders"]],[150,120,90,80])
        self.assertEqual(result["me"]["position"],4)
        self.assertEqual(result["leaders"][1]["orders_count"],2)
        self.assertEqual(set(result["leaders"][1]),{"position","label","spent","orders_count","is_me","avatar_key"})
        self.assertNotIn("private_handle",json.dumps(result))
        self.assertFalse((await self.req("GET","/api/account"))[1]["leaderboard_public"])
        self.assertEqual((await self.req("POST","/api/account/privacy",body={"public":"true"}))[0],400)
        self.assertEqual((await self.req("POST","/api/account/privacy",body={"public":True}))[0],200)
        self.assertEqual((await self.req("GET","/api/leaderboard"))[1]["me"]["label"],"@user")
        main.init()
        self.assertTrue((await self.req("GET","/api/account"))[1]["leaderboard_public"])
        self.assertEqual((await self.req("POST","/api/account/privacy",body={"public":False}))[0],200)
        self.assertEqual((await self.req("GET","/api/leaderboard"))[1]["me"]["label"],"Test <buyer>")

    async def test_referral_percent_migration_and_first_completed_only(self):
        for uid in (42,43,44,45):
            await self.req("GET","/api/account",uid)
        with main.db() as c:
            c.execute("INSERT OR REPLACE INTO settings VALUES('referral_reward','25')")
            c.execute("DELETE FROM settings WHERE key='referral_reward_percent'")
            c.execute("UPDATE users SET referred_by=42 WHERE id IN (43,44,45)")
            first=c.execute("INSERT INTO orders(user_id,total,status) VALUES(43,123.45,'processing')").lastrowid
            second=c.execute("INSERT INTO orders(user_id,total,status) VALUES(43,500,'processing')").lastrowid
            old=c.execute("INSERT INTO orders(user_id,total,status) VALUES(44,100,'completed')").lastrowid
            c.execute("INSERT INTO referral_rewards(referrer_id,invited_user_id,order_id,amount) VALUES(42,44,?,25)",(old,))
            repeat=c.execute("INSERT INTO orders(user_id,total,status) VALUES(44,500,'processing')").lastrowid
            c.execute("INSERT INTO orders(user_id,total,status) VALUES(45,5,'completed')")
            late=c.execute("INSERT INTO orders(user_id,total,status) VALUES(45,500,'processing')").lastrowid
        main.init()
        self.assertEqual((await self.req("GET","/api/referrals",42))[1]["reward_percent"],5)
        result=await main.change_order_status(first,"completed")
        self.assertEqual(result["referral_reward"],6.17)
        self.assertEqual(self.balance(42),6.17)
        for oid in (second,repeat,late):
            self.assertEqual((await main.change_order_status(oid,"completed"))["referral_reward"],0)
        self.assertEqual(self.balance(42),6.17)
        with self.assertRaises(ValueError):await main.change_order_status(first,"completed")
        self.assertEqual((await self.req("GET","/api/referrals",42))[1]["earned"],31.17)
        self.assertEqual((await self.req("POST","/api/admin/settings",999,{"referral_reward_percent":101}))[0],400)
        self.assertEqual((await self.req("POST","/api/admin/settings",999,{"referral_reward_percent":5}))[0],200)

    async def test_leaderboard_avatar_opaque_key_and_eligibility(self):
        import io
        from PIL import Image
        jpg=io.BytesIO()
        Image.new("RGB",(80,80),"purple").save(jpg,format="JPEG")
        photo=SimpleNamespace(file_id="photo",width=80,file_size=len(jpg.getvalue()))
        main.bot.get_user_profile_photos=AsyncMock(return_value=SimpleNamespace(photos=[[photo]]))
        async def download(file_id,destination,timeout):destination.write(jpg.getvalue())
        main.bot.download=AsyncMock(side_effect=download)
        main.LEADER_AVATAR_CACHE.clear()
        self.addCleanup(main.LEADER_AVATAR_CACHE.clear)
        with main.db() as c:
            c.execute("INSERT INTO users(id,name,username) VALUES(43,'Private','secret_handle')")
            c.execute("INSERT INTO orders(user_id,total,status) VALUES(43,100,'completed')")
        _,result=await self.req("GET","/api/leaderboard")
        row=result["leaders"][0]
        self.assertEqual(row["label"],"Private")
        self.assertNotIn("secret_handle",json.dumps(row))
        path="/api/leaderboard/avatar/"+row["avatar_key"]
        self.assertEqual((await self.client.get(path)).status,401)
        self.assertEqual((await self.client.get("/api/leaderboard/avatar/43",headers=auth(42))).status,404)
        for _ in range(2):
            r=await self.client.get(path,headers=auth(42))
            self.assertEqual(r.status,200)
            self.assertEqual(r.headers["Content-Type"],"image/webp")
            self.assertEqual((await r.read())[:4],b"RIFF")
        main.bot.get_user_profile_photos.assert_awaited_once_with(user_id=43,limit=1)
        with main.db() as c:c.execute("UPDATE users SET banned=1 WHERE id=43")
        self.assertEqual((await self.client.get(path,headers=auth(42))).status,404)

    async def test_leaderboard_own_position_outside_top(self):
        await self.req("GET","/api/account",42)
        with main.db() as c:
            c.execute("INSERT INTO orders(user_id,total,status) VALUES(42,1,'completed')")
            for uid in range(1000,1051):
                c.execute("INSERT INTO users(id,name) VALUES(?,'Buyer')",(uid,))
                c.execute("INSERT INTO orders(user_id,total,status) VALUES(?,2,'completed')",(uid,))
        _,result=await self.req("GET","/api/leaderboard")
        self.assertEqual(len(result["leaders"]),50)
        self.assertEqual(result["me"]["position"],52)
        self.assertTrue(result["me"]["is_me"])
        self.assertFalse(any(x["is_me"] for x in result["leaders"]))

    async def test_profile_avatar_uses_only_authenticated_telegram_id(self):
        import io
        from PIL import Image
        jpg=io.BytesIO()
        Image.new("RGB",(80,80),"purple").save(jpg,format="JPEG")
        photo=SimpleNamespace(file_id="photo-id",width=80,file_size=len(jpg.getvalue()))
        main.bot.get_user_profile_photos=AsyncMock(return_value=SimpleNamespace(photos=[[photo]]))
        async def download(file_id,destination,timeout):
            self.assertEqual(file_id,"photo-id")
            destination.write(jpg.getvalue())
        main.bot.download=AsyncMock(side_effect=download)
        r=await self.client.get("/api/account/avatar")
        self.assertEqual(r.status,401)
        r=await self.client.get("/api/account/avatar?user_id=999",headers=auth(42))
        self.assertEqual(r.status,200)
        self.assertEqual(r.headers["Content-Type"],"image/webp")
        self.assertEqual((await r.read())[:4],b"RIFF")
        main.bot.get_user_profile_photos.assert_awaited_once_with(user_id=42,limit=1)
        main.bot.get_user_profile_photos.return_value=SimpleNamespace(photos=[])
        r=await self.client.get("/api/account/avatar",headers=auth(42))
        self.assertEqual(r.status,404)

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
        new_order=await self.buy(1)
        self.assertGreater(new_order["order_id"],oid)
    async def test_reset_clears_input_and_never_reuses_topup_id(self):
        _,old=await self.req("POST","/api/topups",body={"amount":25})
        main.REVIEW_INPUT[42]=(123,5)
        main.TOPUP_INPUT.add(43)
        self.addCleanup(main.clear_input,42)
        self.addCleanup(main.clear_input,43)
        self.assertEqual((await self.req("POST","/api/admin/reset-stats",999,{"confirm":"RESET_USERS_AND_STATS"}))[0],200)
        self.assertNotIn(42,main.REVIEW_INPUT)
        self.assertNotIn(43,main.TOPUP_INPUT)
        _,new=await self.req("POST","/api/topups",body={"amount":25})
        self.assertGreater(new["request_id"],old["request_id"])
        status,_=await self.req("POST","/api/admin/topups/action",999,{"request_id":old["request_id"],"action":"approve"})
        self.assertNotEqual(status,200)
        self.assertEqual(self.balance(),0)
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
    def admin_product_body(self,**changes):
        with main.db() as c:category=c.execute("SELECT category_id FROM products WHERE id=?",(self.pid,)).fetchone()[0]
        body=dict(category_id=category,title="Test quantity item",description="Test",price="0.75",stock=0,min_quantity=50,max_quantity=0,commission_enabled=False)
        return dict(body,**changes)

    async def test_admin_policy_create_edit_and_no_extra_items(self):
        body=self.admin_product_body()
        self.assertEqual((await self.req("POST","/api/admin/products",42,body))[0],403)
        status,result=await self.req("POST","/api/admin/products",999,body)
        self.assertEqual(status,200,result)
        pid=result["product_id"]
        with main.db() as c:
            self.assertEqual(tuple(c.execute("SELECT min_quantity,max_quantity,commission_enabled FROM products WHERE id=?",(pid,)).fetchone()),(50,0,0))
        for bad in ({"min_quantity":0},{"min_quantity":50.5},{"max_quantity":49},{"max_quantity":100001},{"commission_enabled":"false"}):
            self.assertEqual((await self.req("POST","/api/admin/products",999,dict(body,**bad)))[0],400)
        edit=dict(body,product_id=pid,min_quantity=100,max_quantity=1000,commission_enabled=True)
        self.assertEqual((await self.req("POST","/api/admin/products/update",999,edit))[0],200)
        # Legacy edit lacking new payload fields leaves saved policy intact.
        for key in ("min_quantity","max_quantity","commission_enabled"):edit.pop(key)
        edit["title"]="Renamed"
        self.assertEqual((await self.req("POST","/api/admin/products/update",999,edit))[0],200)
        with main.db() as c:
            self.assertEqual(tuple(c.execute("SELECT title,min_quantity,max_quantity,commission_enabled FROM products WHERE id=?",(pid,)).fetchone()),("Renamed",100,1000,1))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM products").fetchone()[0],3)

    async def test_policy_limits_stock_and_invalid_cart_inputs(self):
        with main.db() as c:c.execute("UPDATE products SET min_quantity=50,max_quantity=1000,stock=120 WHERE id=?",(self.second,))
        for qty in (1,49,121,1001,100001,50.5,True):
            self.assertEqual((await self.cart([{"product_id":self.second,"quantity":qty}]))[0],400,qty)
        for qty in (50,100,120):
            self.assertEqual((await self.cart([{"product_id":self.second,"quantity":qty}]))[0],200,qty)
        self.assertEqual((await self.cart([{"product_id":self.second,"quantity":60},{"product_id":self.second,"quantity":61}]))[0],400)
        with main.db() as c:c.execute("UPDATE products SET stock=0,max_quantity=0 WHERE id=?",(self.second,))
        self.assertEqual((await self.cart([{"product_id":self.second,"quantity":100000}]))[0],200)
        self.assertEqual((await self.req("GET","/api/cart"))[1]["items"][0]["quantity"],100000)

    async def test_mixed_commission_checkout_and_cancel(self):
        with main.db() as c:c.execute("UPDATE products SET price=.75,min_quantity=50,max_quantity=500,stock=500,commission_enabled=0 WHERE id=?",(self.second,))
        items=[{"product_id":self.pid,"quantity":2},{"product_id":self.second,"quantity":100}]
        self.assertEqual((await self.cart(items))[0],200)
        with main.db() as c:c.execute("UPDATE users SET balance=200 WHERE id=42")
        _,catalog=await self.req("GET","/api/catalog")
        all_products={p["id"]:p for cat in catalog["catalogs"] for sub in cat["categories"] for p in sub["products"]}
        self.assertEqual(all_products[self.second]["commission_rub"],0)
        self.assertEqual(all_products[self.second]["unit_price"],.75)
        self.assertEqual(all_products[self.pid]["unit_price"],14.69)
        self.assertEqual((await self.req("POST","/api/favorites",body={"product_id":self.second,"action":"add"}))[0],200)
        fav=(await self.req("GET","/api/favorites"))[1]["items"][0]
        self.assertEqual((fav["min_quantity"],fav["max_quantity"],fav["commission_enabled"],fav["unit_price"]),(50,500,0,.75))
        status,order=await self.req("POST","/api/checkout",body={"email":"buyer@gmail.com","expected_items":items,"expected_total":104.38})
        self.assertEqual(status,200,order)
        self.assertAlmostEqual(self.balance(),95.62)
        with main.db() as c:
            lines=[tuple(x) for x in c.execute("SELECT product_id,unit_price,quantity,line_total FROM order_items ORDER BY product_id")]
        self.assertEqual(lines,[(self.pid,14.69,2,29.38),(self.second,.75,100,75.0)])
        self.assertEqual((await self.req("POST","/api/admin/orders/status",999,{"order_id":order["order_id"],"status":"cancelled"}))[0],200)
        self.assertEqual(self.balance(),200)
        with main.db() as c:self.assertEqual(c.execute("SELECT stock FROM products WHERE id=?",(self.second,)).fetchone()[0],500)

    async def test_stale_quantity_and_expected_quote_never_debit(self):
        items=[{"product_id":self.second,"quantity":50}]
        self.assertEqual((await self.cart(items))[0],200)
        with main.db() as c:c.execute("UPDATE users SET balance=10000 WHERE id=42")
        with main.db() as c:c.execute("UPDATE products SET min_quantity=100 WHERE id=?",(self.second,))
        self.assertEqual((await self.req("POST","/api/checkout",body={"email":"buyer@gmail.com"}))[0],400)
        self.assertEqual(self.balance(),10000)
        with main.db() as c:c.execute("UPDATE products SET min_quantity=1 WHERE id=?",(self.second,))
        self.assertEqual((await self.req("POST","/api/checkout",body={"email":"buyer@gmail.com","expected_items":items,"expected_total":500}))[0],409)
        main.add_polling_cart(42,self.second)
        self.assertEqual((await self.req("POST","/api/checkout",body={"email":"buyer@gmail.com","expected_items":items,"expected_total":617}))[0],409)
        self.assertEqual(self.balance(),10000)
        with main.db() as c:self.assertEqual(c.execute("SELECT COUNT(*) FROM orders").fetchone()[0],0)

    async def test_polling_minimum_exact_quantity_and_navigation(self):
        with main.db() as c:c.execute("UPDATE products SET min_quantity=50,max_quantity=200,commission_enabled=0 WHERE id=?",(self.second,))
        await self.cart([])
        self.assertEqual(main.add_polling_cart(42,self.second),50)
        self.assertEqual(main.update_polling_cart(42,self.second,quantity=100),100)
        self.assertEqual((await self.req("GET","/api/cart"))[1]["items"][0]["quantity"],100)
        for qty in (49,201):
            with self.assertRaises(ValueError):main.update_polling_cart(42,self.second,quantity=qty)
        text,markup=main.polling_cart_content(42)
        self.assertIn("1000.00 ₽",text)
        self.assertIn("без комиссии",text)
        self.assertTrue(any(b.callback_data==f"pollqty:{self.second}" for row in markup.inline_keyboard for b in row))
        self.assertEqual(main.update_polling_cart(42,self.second,quantity=50),50)
        with self.assertRaises(ValueError):main.update_polling_cart(42,self.second,delta=-1)
        self.assertEqual(main.update_polling_cart(42,self.second,quantity=0),0)
        self.assertEqual((await self.req("GET","/api/cart"))[1]["items"],[])
        q=SimpleNamespace(data=f"pollqty:{self.second}",from_user=SimpleNamespace(id=42,username="buyer",full_name="Buyer"),answer=AsyncMock(),message=SimpleNamespace(answer=AsyncMock()))
        await main.polling_quantity_start(q)
        self.assertEqual(main.POLL_QUANTITY_INPUT[42],self.second)
        m=SimpleNamespace(from_user=q.from_user,chat=SimpleNamespace(type="private"),text="125",answer=AsyncMock())
        await main.support_messages(m)
        self.assertEqual((await self.req("GET","/api/cart"))[1]["items"][0]["quantity"],125)
        self.assertNotIn(42,main.POLL_QUANTITY_INPUT)
        self.assertTrue(main.F.data.startswith(("pollminus:","pollplus:","pollremove:")).resolve(SimpleNamespace(data="pollplus:1:0")))

    async def test_migration_preserves_existing_cart_and_defaults(self):
        await self.cart([{"product_id":self.pid,"quantity":1}])
        with main.db() as c:
            c.execute("ALTER TABLE cart_items RENAME TO old_cart")
            c.execute("CREATE TABLE cart_items(user_id INTEGER NOT NULL,product_id INTEGER NOT NULL,quantity INTEGER NOT NULL DEFAULT 1 CHECK(quantity BETWEEN 1 AND 99),updated_at TEXT DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(user_id,product_id),FOREIGN KEY(user_id) REFERENCES users(id))")
            c.execute("INSERT INTO cart_items SELECT * FROM old_cart")
            c.execute("DROP TABLE old_cart")
            for column in ("min_quantity","max_quantity","commission_enabled"):
                c.execute(f"ALTER TABLE products DROP COLUMN {column}")
        main.init();main.init()
        with main.db() as c:
            self.assertEqual(tuple(c.execute("SELECT min_quantity,max_quantity,commission_enabled FROM products WHERE id=?",(self.pid,)).fetchone()),(1,99,1))
            self.assertEqual(c.execute("SELECT quantity FROM cart_items WHERE user_id=42 AND product_id=?",(self.pid,)).fetchone()[0],1)
            c.execute("UPDATE products SET min_quantity=50,max_quantity=0 WHERE id=?",(self.second,))
        self.assertEqual((await self.cart([{"product_id":self.second,"quantity":1000}]))[0],200)
        self.assertEqual((await self.req("GET","/api/cart"))[1]["items"][0]["quantity"],1000)

    def test_independent_emoji_ids(self):
        for emoji,eid in (("✈️","5330237710655306682"),("✈","5330237710655306682"),("🌟","5848259999763011021"),("🔔","5789440723292000849")):
            self.assertEqual(main.catalog_emoji_id(emoji),eid)
            self.assertEqual(main.standard_emoji_id(emoji),eid)
            self.assertEqual(main.premium_text(emoji).count("<tg-emoji "),1)
            self.assertIn(eid,main.premium_text(emoji))

    def test_premium_emoji_no_nested_tags(self):
        out=main.premium_text("🛍️")
        self.assertEqual(out.count("<tg-emoji "),1)

    async def test_delivery_recipient_validation_and_admin_history(self):
        items=[{"product_id":self.pid,"quantity":1}]
        await self.cart(items)
        with main.db() as c:c.execute("UPDATE users SET balance=100 WHERE id=42")
        for payload in ([],{"delivery_method":"fax","email":"a@example.com"},{"delivery_method":"telegram","recipient_username":"https://t.me/friend"},{"delivery_method":"telegram","email":"buyer@gmail.com"},{"delivery_method":"email","email":"bad@domain"},{"delivery_method":"telegram","recipient_username":12345}):
            self.assertEqual((await self.req("POST","/api/checkout",body=payload))[0],400)
            self.assertEqual(self.balance(),100)
        status,result=await self.req("POST","/api/checkout",body={"delivery_method":"telegram","recipient_username":"GiftFriend","expected_items":items,"expected_total":14.69})
        self.assertEqual(status,200,result)
        self.assertEqual(self.balance(),85.31)
        self.assertIn("@GiftFriend",self.send.call_args.args[1])
        self.assertIn("Username покупателя: @user",self.send.call_args.args[1])
        for url,uid in (("/api/account",42),("/api/admin/orders",999)):
            _,history=await self.req("GET",url,uid)
            order=history["orders"][0]
            self.assertEqual((order["delivery_method"],order["recipient_username"],order["email"]),("telegram","@GiftFriend",""))
        _,other=await self.req("GET","/api/account",43)
        self.assertEqual(other["orders"],[])
        await self.cart([{"product_id":self.second,"quantity":1}])
        status,result=await self.req("POST","/api/checkout",body={"delivery_method":"email","email":"Gift+test@Example.org"})
        self.assertEqual(status,200,result)
        _,history=await self.req("GET","/api/account")
        self.assertEqual((history["orders"][0]["email"],history["orders"][0]["recipient_username"]),("Gift+test@example.org",""))

    async def test_delivery_migration_preserves_email(self):
        order=await self.buy(1)
        with main.db() as c:
            c.execute("ALTER TABLE orders DROP COLUMN delivery_method")
            c.execute("ALTER TABLE orders DROP COLUMN recipient_username")
        main.init();main.init()
        _,history=await self.req("GET","/api/account")
        self.assertEqual(history["orders"][0]["id"],order["order_id"])
        self.assertEqual(history["orders"][0]["email"],"buyer@gmail.com")
        self.assertEqual(history["orders"][0]["delivery_method"],"email")
        self.assertEqual(history["orders"][0]["recipient_username"],"")

    async def test_polling_delivery_confirmation_stale_and_duplicate(self):
        await self.cart([{"product_id":self.pid,"quantity":1}])
        with main.db() as c:c.execute("UPDATE users SET balance=100 WHERE id=42")
        user=SimpleNamespace(id=42,username="buyer",full_name="Buyer")
        q=SimpleNamespace(from_user=user,message=SimpleNamespace(answer=AsyncMock()),answer=AsyncMock(),data="pollcheckout")
        self.addCleanup(main.clear_input,42)
        await main.polling_checkout(q)
        self.assertEqual(self.balance(),100)
        first=q.message.answer.call_args.kwargs["reply_markup"].inline_keyboard
        q.data=first[1][0].callback_data
        await main.polling_delivery_choice(q)
        m=SimpleNamespace(from_user=user,chat=SimpleNamespace(type="private"),text="invalid user",answer=AsyncMock())
        await main.support_messages(m)
        self.assertIn(42,main.POLL_RECIPIENT_INPUT)
        m.text="@gift_friend";await main.support_messages(m)
        old=m.answer.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        self.assertEqual(self.balance(),100)
        q.data=first[0][0].callback_data;await main.polling_delivery_choice(q)
        m.text="gift@example.org";await main.support_messages(m)
        pay=m.answer.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        q.data=old;await main.polling_checkout_confirm(q)
        self.assertEqual(self.balance(),100)
        q.data=pay;await main.polling_checkout_confirm(q)
        self.assertEqual(self.balance(),85.31)
        q.data=pay;await main.polling_checkout_confirm(q)
        self.assertEqual(self.balance(),85.31)
        _,history=await self.req("GET","/api/account")
        self.assertEqual(len(history["orders"]),1)
        self.assertEqual(history["orders"][0]["email"],"gift@example.org")

if __name__=="__main__":unittest.main()
