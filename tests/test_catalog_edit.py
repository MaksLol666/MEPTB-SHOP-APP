"""Catalog edits via the actual HTTP and Telegram update handlers, no live requests."""
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

os.environ["BOT_TOKEN"]="123456:test-token"
os.environ["ADMIN_ID"]="999"
from aiohttp.test_utils import TestClient, TestServer
from aiogram import Bot
from aiogram.types import Update
import main

def headers(uid):
    fields={"auth_date":str(int(time.time())),"user":json.dumps({"id":uid,"first_name":"Test"})}
    check="\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
    secret=hmac.new(b"WebAppData",main.TOKEN.encode(),hashlib.sha256).digest()
    fields["hash"]=hmac.new(secret,check.encode(),hashlib.sha256).hexdigest()
    return {"X-Telegram-Init-Data":urlencode(fields)}

class CatalogEditTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base=Path(temp.name)
        paths=patch.multiple(main,DATA_DIR=base,DB_PATH=base/"shop.db",IMAGE_DIR=base/"media",ASSET_DIR=base/"assets")
        paths.start()
        self.addCleanup(paths.stop)
        main.init()
        with main.db() as c:
            self.cat=c.execute("INSERT INTO catalogs(title,emoji,image_url) VALUES('Catalog','🎮','https://example.test/a')").lastrowid
            self.other=c.execute("INSERT INTO catalogs(title,emoji) VALUES('Other','📦')").lastrowid
            self.category=c.execute("INSERT INTO categories(catalog_id,title,emoji,image_url) VALUES(?,'Category','📁','https://example.test/b')",(self.cat,)).lastrowid
            self.pid=c.execute("INSERT INTO products(category_id,title,description,price,stock,image_url,min_quantity,max_quantity,commission_enabled) VALUES(?,'Product','Original',12.35,20,'https://example.test/c',2,9,0)",(self.category,)).lastrowid
        self.client=TestClient(TestServer(main.create_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
    async def api(self,path,body,uid=999):
        r=await self.client.post("/api/admin/"+path+"/update",json=body,headers=headers(uid))
        return r.status,await r.json()
    def row(self,table,ident):
        with main.db() as c:return dict(c.execute(f"SELECT * FROM {table} WHERE id=?",(ident,)).fetchone())
    async def test_http_edits_and_non_admin_denied(self):
        status,_=await self.api("catalogs",{"catalog_id":self.cat,"title":"Bad"},42)
        self.assertEqual(status,403)
        status,_=await self.api("catalogs",{"catalog_id":self.cat,"title":"Other"})
        self.assertEqual(status,409)
        status,_=await self.api("catalogs",{"catalog_id":self.cat,"title":"Renamed","emoji":"💎"})
        self.assertEqual(status,200)
        row=self.row("catalogs",self.cat)
        self.assertEqual((row["title"],row["emoji"],row["image_url"]),("Renamed","💎","https://example.test/a"))
        status,_=await self.api("categories",{"category_id":self.category,"title":"Moved","emoji":"🪙","catalog_id":self.other})
        self.assertEqual(status,200)
        self.assertEqual(self.row("categories",self.category)["catalog_id"],self.other)
        status,_=await self.api("products",{"product_id":self.pid,"title":"🔥 Product","price":"25.45","stock":7})
        self.assertEqual(status,200)
        product=self.row("products",self.pid)
        self.assertEqual((product["title"],product["description"],product["price"],product["stock"],product["image_url"],product["min_quantity"],product["max_quantity"],product["commission_enabled"]),("🔥 Product","Original",25.45,7,"https://example.test/c",2,9,0))
        status,_=await self.api("products",{"product_id":self.pid,"category_id":999999})
        self.assertEqual(status,404)
        self.assertEqual(self.row("products",self.pid),product)
        status,_=await self.api("categories",{"category_id":999999,"title":"Nope"})
        self.assertEqual(status,404)
        status,_=await self.api("products",{"product_id":self.pid,"stock":3,"min_quantity":10,"max_quantity":9})
        self.assertEqual(status,400)
        self.assertEqual(self.row("products",self.pid),product)
    async def test_polling_commands_dispatch(self):
        telegram=Bot("123456:test-token")
        self.addAsyncCleanup(telegram.session.close)
        async def send(text,uid=999):
            update=Update.model_validate({"update_id":123,"message":{"message_id":456,"date":int(time.time()),"chat":{"id":uid,"type":"private"},"from":{"id":uid,"is_bot":False,"first_name":"Test"},"text":text}})
            with patch.object(Bot,"__call__",new_callable=AsyncMock) as call:
                await main.dp.feed_update(telegram,update)
                return call.call_args.args[0].text if call.called else ""
        self.assertIn("сохранены",await send(f"/editcatalog {self.cat} | New | 💜"))
        self.assertEqual(self.row("catalogs",self.cat)["emoji"],"💜")
        self.assertIn("сохранены",await send(f"/editcategory {self.category} | ~ | 💎 | {self.other}"))
        self.assertEqual(self.row("categories",self.category)["title"],"Category")
        self.assertEqual(self.row("categories",self.category)["catalog_id"],self.other)
        self.assertIn("сохранены",await send(f"/editproduct {self.pid} | 🪙 New | 14.25 | ~ | -"))
        self.assertEqual(self.row("products",self.pid)["description"],"")
        self.assertEqual(self.row("products",self.pid)["stock"],20)
        await send(f"/editcatalog {self.cat} | Unauthorized",42)
        self.assertEqual(self.row("catalogs",self.cat)["title"],"New")
        self.assertIn("не найден",await send("/editproduct 999999 | Nope"))
