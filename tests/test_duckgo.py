"""DuckGO SCI payment lifecycle against temporary SQLite; no real payments."""
import asyncio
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
from urllib.parse import parse_qs, urlencode, urlsplit

os.environ["BOT_TOKEN"]="123456:test-token"
os.environ["ADMIN_ID"]="999"
from aiohttp.test_utils import TestClient, TestServer
from aiogram import Bot
from aiogram.types import Update
import main

def auth(uid):
    fields={"auth_date":str(int(time.time())),"user":json.dumps({"id":uid,"first_name":"Buyer","username":"buyer"})}
    check="\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
    secret=hmac.new(b"WebAppData",main.TOKEN.encode(),hashlib.sha256).digest()
    fields["hash"]=hmac.new(secret,check.encode(),hashlib.sha256).hexdigest()
    return {"X-Telegram-Init-Data":urlencode(fields)}

class DuckgoTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base=Path(temp.name)
        patcher=patch.multiple(main,DATA_DIR=base,DB_PATH=base/"shop.db",IMAGE_DIR=base/"media",ASSET_DIR=base/"assets",
            DUCKGO_ENABLED=True,DUCKGO_MODE="live",DUCKGO_MERCHANT_ID="12345",DUCKGO_SECRET_1="test-secret-one",
            DUCKGO_SECRET_2="test-secret-two",DUCKGO_PAYMENT_URL="https://pay.fk.money/",DUCKGO_SBP_METHOD="42")
        patcher.start();self.addCleanup(patcher.stop)
        self.send=AsyncMock()
        bp=patch.object(main,"bot",SimpleNamespace(send_message=self.send,get_me=AsyncMock(return_value=SimpleNamespace(username="test_bot"))))
        bp.start();self.addCleanup(bp.stop)
        main.init()
        self.client=TestClient(TestServer(main.create_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
    async def req(self,method,path,uid=42,body=None):
        opts={"headers":auth(uid)}
        if body is not None:opts["json"]=body
        response=await self.client.request(method,path,**opts)
        return response.status,await response.json()
    async def create(self,amount="123.45",uid=42):
        return await self.req("POST","/api/payments/duckgo/create",uid,{"amount":amount})
    def fields(self,oid,amount="123.45",provider="987654",merchant="12345",secret="test-secret-two"):
        signature=hashlib.md5(f"{merchant}:{amount}:{secret}:{oid}".encode()).hexdigest()
        return {"MERCHANT_ID":merchant,"AMOUNT":amount,"MERCHANT_ORDER_ID":oid,"SIGN":signature,"intid":provider}
    async def webhook(self,data):
        r=await self.client.post("/api/payments/duckgo",data=data)
        return r.status,await r.text()
    def balance(self,uid=42):
        with main.db() as c:
            r=c.execute("SELECT balance FROM users WHERE id=?",(uid,)).fetchone()
            return r[0] if r else None
    def txcount(self):
        with main.db() as c:return c.execute("SELECT COUNT(*) FROM balance_transactions WHERE type='topup'").fetchone()[0]
    async def test_config_auth_amount_and_link(self):
        r=await self.client.post("/api/payments/duckgo/create",json={"amount":100})
        self.assertEqual(r.status,401)
        with patch.object(main,"DUCKGO_ENABLED",False):
            self.assertEqual((await self.create())[0],503)
        for value in (True,None,"nan","inf","10.001","1e2","-10","9.99","100000.01"):
            self.assertEqual((await self.create(value))[0],400,value)
        status,p=await self.create()
        self.assertEqual(status,200,p)
        query=parse_qs(urlsplit(p["payment_url"]).query)
        self.assertEqual(query["i"],["42"])
        self.assertEqual(query["oa"],["123.45"])
        self.assertEqual(query["currency"],["RUB"])
        self.assertEqual(query["m"],["12345"])
        self.assertEqual(query["s"],[hashlib.md5(f"12345:123.45:test-secret-one:RUB:{p['id']}".encode()).hexdigest()])
        self.assertNotIn("test-secret",p["payment_url"])
        self.assertEqual(self.balance(),0)
        self.assertEqual((await self.create())[1]["id"],p["id"])
        other=await self.req("GET","/api/account",43)
        self.assertEqual(other[1]["duckgo_payments"],[])
        account=await self.req("GET","/api/account")
        self.assertEqual(account[1]["duckgo_payments"][0]["id"],p["id"])
        self.assertTrue(account[1]["duckgo_available"])
    async def test_signed_webhook_validates_and_credits_exactly_once(self):
        _,p=await self.create()
        oid=p["id"]
        invalid=self.fields(oid,secret="wrong")
        self.assertEqual((await self.webhook(invalid))[0],403)
        self.assertEqual((await self.webhook(self.fields(oid,merchant="666")))[0],403)
        self.assertEqual((await self.webhook(self.fields(oid,amount="123.46")))[0],409)
        self.assertEqual((await self.webhook(self.fields(oid,amount="123.451")))[0],400)
        self.assertEqual((await self.webhook(self.fields("sbp1_"+"a"*32)))[0],404)
        self.assertEqual(self.balance(),0)
        payload=self.fields(oid,amount="123.4500")
        results=await asyncio.gather(self.webhook(payload),self.webhook(payload))
        self.assertEqual(results,[(200,"YES"),(200,"YES")])
        self.assertEqual(self.balance(),123.45)
        self.assertEqual(self.txcount(),1)
        self.assertEqual((await self.webhook(self.fields(oid,provider="123")))[0],409)
        main.init()
        self.assertEqual(await self.webhook(payload),(200,"YES"))
        self.assertEqual(self.balance(),123.45)
        _,other=await self.create("100.01")
        self.assertEqual((await self.webhook(self.fields(other["id"],amount="100.01")))[0],409)
        self.assertEqual(self.balance(),123.45)
        _,history=await self.req("GET","/api/account")
        paid=[x for x in history["duckgo_payments"] if x["id"]==oid][0]
        self.assertEqual(paid["status"],"paid")
        self.assertNotIn("payment_url",paid)
    async def test_test_mode_never_credits_and_old_live_invoice_settles_if_creation_disabled(self):
        _,live=await self.create()
        with patch.object(main,"DUCKGO_ENABLED",False):
            self.assertEqual(await self.webhook(self.fields(live["id"])),(200,"YES"))
        self.assertEqual(self.balance(),123.45)
        with patch.object(main,"DUCKGO_MODE","test"):
            self.assertEqual((await self.create())[0],503)
            _,test=await self.create(uid=999)
            self.assertEqual(test["mode"],"test")
            self.assertEqual(await self.webhook(self.fields(test["id"],provider="777")),(200,"YES"))
            self.assertEqual(self.balance(999),0)
            self.assertEqual((await self.req("GET","/api/account",999))[1]["duckgo_payments"][0]["status"],"test_paid")
        self.assertEqual(self.txcount(),1)
    async def test_no_reset_while_live_pending_and_no_recredit_after_reset(self):
        _,p=await self.create()
        data={"confirm":"RESET_USERS_AND_STATS"}
        self.assertEqual((await self.req("POST","/api/admin/reset-stats",999,data))[0],409)
        payload=self.fields(p["id"])
        self.assertEqual(await self.webhook(payload),(200,"YES"))
        self.assertEqual((await self.req("POST","/api/admin/reset-stats",999,data))[0],200)
        self.assertEqual(await self.webhook(payload),(200,"YES"))
        _,account=await self.req("GET","/api/account")
        self.assertEqual(account["balance"],0)
        self.assertEqual(self.txcount(),0)
        self.assertEqual(account["duckgo_payments"][0]["status"],"paid")
    async def test_reset_hides_test_invoices_without_losing_audit(self):
        with patch.object(main,"DUCKGO_MODE","test"):
            _,pending=await self.create(uid=999)
            _,paid=await self.create("20.00",uid=999)
            self.assertEqual(await self.webhook(self.fields(paid["id"],amount="20.00",provider="777")),(200,"YES"))
            status,_=await self.req("POST","/api/admin/reset-stats",999,{"confirm":"RESET_USERS_AND_STATS"})
            self.assertEqual(status,200)
            self.assertEqual((await self.req("GET","/api/account",999))[1]["duckgo_payments"],[])
            main.init()
            self.assertEqual((await self.req("GET","/api/account",999))[1]["duckgo_payments"],[])
            _,new=await self.create(uid=999)
            self.assertNotEqual(new["id"],pending["id"])
            callback=self.fields(pending["id"])
            self.assertEqual(await self.webhook(callback),(200,"YES"))
            self.assertEqual(await self.webhook(callback),(200,"YES"))
            self.assertEqual(self.balance(999),0)
            self.assertEqual(self.txcount(),0)
            self.assertEqual([x["id"] for x in (await self.req("GET","/api/account",999))[1]["duckgo_payments"]],[new["id"]])
            with main.db() as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM duckgo_payments WHERE hidden_at IS NOT NULL").fetchone()[0],2)

    async def test_hide_only_own_test_invoice_and_create_new(self):
        _,live=await self.create()
        path="/api/payments/duckgo/hide-test"
        self.assertEqual((await self.req("POST",path,42,{"id":live["id"]}))[0],409)
        with patch.object(main,"DUCKGO_MODE","test"):
            _,test=await self.create(uid=999)
            self.assertEqual((await self.req("POST",path,42,{"id":test["id"]}))[0],404)
            self.assertEqual((await self.req("POST",path,999,{"id":test["id"]}))[0],200)
            self.assertEqual((await self.req("POST",path,999,{"id":test["id"]}))[0],200)
            self.assertEqual((await self.req("GET","/api/account",999))[1]["duckgo_payments"],[])
            _,new=await self.create(uid=999)
            self.assertNotEqual(new["id"],test["id"])
            self.assertEqual(await self.webhook(self.fields(test["id"])),(200,"YES"))
            self.assertEqual(self.balance(999),0)

    async def test_webhook_http_contract_and_manual_topup_unchanged(self):
        r=await self.client.get("/api/payments/duckgo")
        self.assertEqual(r.status,200)
        self.assertNotEqual(await r.text(),"YES")
        r=await self.client.post("/api/payments/duckgo",json={})
        self.assertEqual(r.status,415)
        r=await self.client.post("/api/payments/duckgo",data=[("SIGN","a"),("SIGN","b")])
        self.assertEqual(r.status,400)
        _,manual=await self.req("POST","/api/topups",body={"amount":25})
        self.assertEqual((await self.req("POST","/api/admin/topups/action",999,{"request_id":manual["request_id"],"action":"approve"}))[0],200)
        self.assertEqual(self.balance(),25)
        self.assertEqual((await self.req("GET","/api/admin/topups",42))[0],403)
        self.assertEqual((await self.req("GET","/api/admin/topups",999))[0],200)
    async def test_polling_entry_point_and_ownership(self):
        telegram=Bot("123456:test-token")
        self.addAsyncCleanup(telegram.session.close)
        self.addCleanup(main.clear_input,42)
        async def feed(data):
            u=Update.model_validate({"update_id":123,**data})
            with patch.object(Bot,"__call__",new_callable=AsyncMock) as call:
                await main.dp.feed_update(telegram,u)
                return [x.args[0] for x in call.call_args_list]
        buyer={"id":42,"is_bot":False,"first_name":"Buyer"}
        msg={"message_id":456,"date":int(time.time()),"chat":{"id":42,"type":"private"},"from":buyer,"text":"x"}
        def cb(value):
            return {"callback_query":{"id":"cb","from":buyer,"chat_instance":"test","message":msg,"data":value}}
        actions=await feed(cb("topup_start"))
        markup=next(m.reply_markup for m in actions if getattr(m,"reply_markup",None))
        self.assertEqual(markup.inline_keyboard[0][0].callback_data,"duckgo_start")
        await feed(cb("duckgo_start"))
        actions=await feed({"message":dict(msg,text="123.45")})
        markup=next(m.reply_markup for m in actions if getattr(m,"reply_markup",None))
        self.assertTrue(markup.inline_keyboard[0][0].url.startswith("https://pay.fk.money/"))
        data=markup.inline_keyboard[1][0].callback_data
        self.assertIn("duckgo_check:",data)
        await feed(cb(data))
        self.assertEqual(self.balance(),0)
        self.assertEqual(await self.webhook(self.fields(data.split(":",1)[1])),(200,"YES"))
        self.assertEqual(self.balance(),123.45)
