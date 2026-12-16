# MËPTB Shop — prototype 0.1

Polling Telegram bot + Telegram Mini App backed by one SQLite database.

## Included
- aiogram 3 polling bot.
- Catalogs, categories and products shared with the Mini App API.
- Product stock value 0 means unlimited.
- Admin commands: create catalog/category/product, hide product, ban/unban, set commission and exchange rate.
- Basic support ticket forwarding and admin reply command.
- Responsive dark purple Mini App.
- Telegram WebApp initData HMAC validation on the API.

## Setup
1. Python 3.11+
2. `pip install -r requirements.txt`
3. Copy `.env.example` to `.env`
4. Set `BOT_TOKEN`, `ADMIN_ID`, and the public HTTPS `WEBAPP_URL`.
5. Run `python main.py`.

The process starts the Telegram polling bot and an aiohttp web/API server on `WEB_SERVER_PORT`. Configure your hosting/proxy so the Mini App HTTPS URL reaches this server and serves `webapp/index.html`.

## Admin commands
- `/id` — show Telegram ID
- `/list` — list catalog/category/product IDs
- `/addcatalog Name | 🎮`
- `/addcategory CATALOG_ID | Name | 📁`
- `/addproduct CATEGORY_ID | Name | price_RUB | stock | description`
- `/deleteproduct PRODUCT_ID`
- `/ban USER_ID`, `/unban USER_ID`
- `/setrate USD_RUB`
- `/setcommission USD`
- `/reply USER_ID message`

The initial Brawl Stars and OpenAI catalogs are seeded automatically. Their categories/products can be added from the admin commands.

## Prototype limitations
- The exchange rate is manually configurable for now; automatic rate refresh is not implemented yet.
- Ordering, payment processing, stock reservation, and a full admin UI inside the Mini App are not implemented yet.
- Mini App currently reads the shared database; changes made via bot commands appear there immediately after refresh.
- Never ask users to send passwords or one-time login codes to support. Authentication codes must only be entered by the account owner on the official service page.
- Keep `.env` private; never commit your bot token.
