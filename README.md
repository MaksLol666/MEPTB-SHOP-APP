# MËPTB Shop — Telegram store

Polling Telegram bot + Telegram Mini App backed by one SQLite database.

## Included
- aiogram 3 polling bot.
- Catalogs, categories and products shared with the Mini App API.
- Product stock value 0 means unlimited.
- Admin commands: create catalog/category/product, hide product, ban/unban, set commission and exchange rate.
- Support ticket forwarding for text and media, with admin replies by replying directly to a forwarded customer message.
- Responsive dark purple Mini App.
- Telegram WebApp initData HMAC validation on the API.
- Shared persistent cart between polling bot and Mini App.
- Favorites, buyer order and wallet history, and order status tracking.
- Referral links with one-time reward after the invited user's first completed order; reward is credited to the referrer's main balance.
- Admin sales analytics and queued broadcasts to all registered users (text, optional HTTPS image and URL button).

## Setup
1. Python 3.11+
2. `pip install -r requirements.txt`
3. Copy `.env.example` to `.env`
4. Set `BOT_TOKEN`, `ADMIN_ID`, and the public HTTPS `WEBAPP_URL`.
5. Run `python main.py`.

The process starts the Telegram polling bot and an aiohttp web/API server. On startup it also configures the bot's Telegram chat menu button to open the Mini App when `WEBAPP_URL` is a valid public HTTPS URL. The server uses the hosting-provided `PORT` environment variable when present, otherwise `WEB_SERVER_PORT` (default `3000`). Configure your hosting/proxy so the public HTTPS Mini App URL reaches this port and serves `webapp/index.html`. A bot process alone does not make the Mini App publicly reachable unless the host exposes this HTTP port.

## Admin commands
- `/id` — show Telegram ID
- `/app` — send an inline button that opens the Mini App inside Telegram
- `/list` — list catalog/category/product IDs
- `/addcatalog Name | 🎮`
- `/addcategory CATALOG_ID | Name | 📁`
- `/addproduct CATEGORY_ID | Name | price_RUB | stock | description`
- `/deleteproduct PRODUCT_ID`
- `/ban USER_ID`, `/unban USER_ID`
- `/setrate USD_RUB`
- `/setcommission USD`
- `/reply USER_ID message` — legacy text-only support reply\n- `/closeticket USER_ID` — close the user’s open support ticket\n- `/admin` — show the admin command guide

The initial Brawl Stars and OpenAI catalogs are seeded automatically. Their categories/products can be added from the admin commands.

## Prototype limitations
- USD/RUB is refreshed automatically from the Central Bank of Russia XML feed on startup and every 6 hours. If CBR is unavailable, the last saved rate remains in use. The Mini App admin page displays the rate source and synchronization time. `/setrate` can set a temporary manual rate until the next successful CBR refresh.
- Checkout uses the internal wallet balance. Manual top-up approval remains available; DuckGO SCI is optional, disabled by default, and must be configured and tested before live use.
- Referral reward defaults to 5% of the first completed order merchandise total (excluding the EXPRESS fee) and can be changed or disabled (0%) in Mini App admin → Statistics.
- Broadcasts include every registered Telegram user; users who blocked the bot are counted as delivery failures. Queued/in-progress broadcasts resume after a process restart.
- Mini App and polling bot read/write the same SQLite database. Admins can create products in the Mini App; products become visible in the polling catalog immediately.
- The Mini App admin page includes category selection, title, description, RUB price, stock (0 = unlimited), and optional HTTPS image URL.
- Admin Mini App API requests validate Telegram WebApp initData and enforce ADMIN_ID server-side.
- Never ask users to send passwords or one-time login codes to support. Authentication codes must only be entered by the account owner on the official service page.
- Keep `.env` private; never commit your bot token.


## Mini App design and store branding
- The Mini App uses a responsive dark-purple storefront layout with game/catalog cards, category cards, product grid/list view, search, and profile screen.
- Main admin can open **Управление магазином** inside the Mini App.
- In **Оформление**, the admin can upload the store logo, home banner, welcome text, and images for existing catalogs, categories, and products.
- In **Товары**, the admin can create products and upload product images.
- Store branding assets are saved in `data/store_assets/`; product images are saved in `data/product_images/`. Both directories and the SQLite database must persist across container restarts and deployments.
- The app automatically adds a SQLite migration for `image_url` columns on existing catalogs and categories.


## Admin catalog management and image optimization
- The Mini App admin panel has separate sections for creating catalogs (games), categories inside a catalog, and products inside a category.
- Catalogs and categories are created through authenticated admin-only API endpoints; existing records remain in SQLite.
- Uploaded product, catalog, category, logo, and banner images are automatically normalized to WebP using Pillow.
- Image processing applies EXIF orientation, preserves aspect ratio, resizes only when a side exceeds 1800 px, and uses high-quality WebP encoding (quality 88, with a smaller fallback if needed).
- Uploads accept source files up to 15 MB; optimized WebP output is limited to 5 MB.
- Install Pillow through `requirements.txt` when deploying. The host must persist `data/meptb_shop.db`, `data/product_images/`, and `data/store_assets/`.


## Editing existing products
- In Mini App admin panel, open **Товары** and choose **Изменить** beside a product.
- The edit form allows changing category, title, description, price, stock, and optionally replacing the image.
- Leaving the image field empty preserves the current product image.
- Product updates use an authenticated admin-only endpoint and update the existing SQLite row, preserving its product ID.


## Cart, wallet and order management
- Buyers can add active products to the cart, adjust quantities, and submit checkout using their account balance.
- The checkout API revalidates products, quantities, stock and current store commission on the server, then creates an order and debits the wallet in one SQLite transaction.
- Account page shows balance, order history and balance transaction history.
- Balance top-ups are manual requests: the administrator receives a Telegram notification and approves or rejects the request from the Mini App admin panel.
- Admin order management supports new, processing, executing, completed and cancelled statuses. Cancelling an order refunds the wallet and restores finite stock.
- No payment provider is connected yet. A manual top-up request is not proof of payment; approve it only after independently receiving funds.
- Database migrations add wallet balance and order/transaction tables without deleting existing users or products.


## Store growth and operations
- Main menu in the polling bot includes Favorites, My Purchases and Referrals.
- /stats shows a compact all-time report; Mini App admin → Statistics shows all-time, today, 30-day and daily sales, popular products, cancellations and referral payouts.
- /broadcast TEXT starts a text broadcast from the polling bot. Mini App admin → Broadcast supports text, an optional HTTPS image URL and an optional HTTPS URL button, with sent/failed counters.
- Admin order status flow: new → processing → executing → completed. Cancellation refunds the buyer and restores finite stock. A referral reward is issued only once, when an invited user's order first reaches completed.
- Referral reward percentage is configurable by the main admin; the default is 5% and 0 disables rewards. Existing payouts are preserved, and rewards are calculated from the first completed order only.

## Regression checks
Run `python -m unittest discover -s tests -v` after installing the dependencies. Tests use an isolated temporary database and mock Telegram messages. They cover authentication, shared cart, checkout and cancellation, top-up idempotency, review publishing, and statistics reset. No live orders or users are modified.

Stock value -1 means sold out; 0 remains unlimited. Admins can view hidden/sold-out items, change visibility, and replenish them without creating a new product. Email is for order-related delivery only; never request or forward passwords or verification codes.

## Product quantity and commission settings
Mini App → Управление магазином → Товары → Добавить / Изменить:
- **Цена за единицу**: the amount in RUB for one unit of the product.
- **Минимум в заказе**: default 1, set 50 for a product sold in a minimum of 50 units.
- **Максимум в заказе**: 0 means no product-specific limit (safety limit 100,000 units per product); otherwise it must be at least the minimum. Finite stock is always respected.
- **Комиссия**: turn it off for selected products; their displayed unit price and actual wallet charge exclude the global USD commission.

Existing products keep their prior behavior: minimum 1, maximum 99, commission enabled. The database migrates existing cart rows and product settings without touching orders, users or balances. Admins can choose the quantity policies freely. No new catalogs or products are added by this upgrade.
Polling buyers can enter an exact quantity or use +/- and remove controls. The Mini App and polling checkout revalidate stock and limits; the new clients verify the displayed cart and amount before debit. /productlimits ID MIN MAX COMMISSION (0/1) changes these settings in the polling admin.
Independent Telegram custom emoji: ✈️, 🌟 and 🔔 use their configured IDs for button and HTML text rendering.

### Order delivery

At checkout, the buyer selects email or Telegram and enters the recipient's
address or username (including a friend's username for a gift). This is
available in both the Mini App and the polling bot. The polling bot asks for
explicit confirmation before debiting the buyer's balance. The selected
destination is recorded on the order, in the buyer's order history, and in
the administrator's order notification and order list. Existing orders keep
their original email. Recipient format is validated, but account ownership
and deliverability are not verified; fulfillment is still done by the shop
administrator, not by an automatic Telegram message or email sender.

### Editing the existing catalog

In the Mini App, use the admin tabs Catalogs, Categories or Products and tap
Edit. The prefilled form updates the existing entry by ID, without recreating
it. Category and product forms allow selecting the parent catalog/category.
The existing photo, price, stock and order limits are preserved if unchanged.

Polling administration also supports:
- `/editcatalog ID | title | emoji`
- `/editcategory ID | title | emoji | catalog ID`
- `/editproduct ID | title | price | stock | description | category ID | min | max | commission (0/1) | visibility (0/1)`

Use `~` for fields to leave unchanged, or `-` to clear the product description.
Use `/list` to find IDs. Product titles can include emoji.

## СБП №1 — DuckGO (SCI)

Optional automatic RUB wallet top-ups in the polling bot and Mini App.
The integration is implemented using the published [FreeKassa SCI specification](https://docs.freekassa.net/) and [DuckGO Telegram FAQ](https://duckgo.io/faq/61).
The DuckGO activation form uses the same two-secret/notification-URL pattern,
but the operator must confirm the currently accepted checkout URL, method ID
and SCI compatibility in their DuckGO merchant account/support before live use.
SCI method 42 preselects SBP; the payment page may allow changing the method.

### Bothost configuration and activation
1. Deploy the new code from Git, preserving the database directory.
2. In Bothost environment variables set:
   - `DUCKGO_ENABLED=1`
   - `DUCKGO_MODE=test` (only ADMIN_ID sees the method; test callbacks do not credit balance)
   - `DUCKGO_MERCHANT_ID` — merchant/store ID
   - `DUCKGO_SECRET_1` — secret word 1
   - `DUCKGO_SECRET_2` — secret word 2 (distinct from the first)
   - `DUCKGO_PAYMENT_URL` — confirmed public HTTPS SCI form URL (default from published docs: `https://pay.fk.money/`)
   - `DUCKGO_SBP_METHOD` — confirmed SBP method ID (default `42`)
3. Restart the bot. In the DuckGO activation form use the actual public
   Bothost Mini App base URL plus `/api/payments/duckgo` as Notification URL,
   method **POST**. Set Success and Failure URLs to
   `https://t.me/MEPTB_SHOP_APP`, method **GET**.
4. Save/verify and enable provider test mode/payment confirmation. Perform
   an administrator-only test invoice; confirm it is marked test-paid and the
   real balance stays unchanged. Test credentials or signatures should never
   be published. GET at the notification endpoint is only a reachability check,
   not a payment confirmation; the POST endpoint accepts only valid known
   signed invoices.
5. Confirm the provider's actual onboarding and settlement requirements and
   any Telegram permission required for this use. Switch **both** the merchant
   and Bothost to live mode (`DUCKGO_MODE=live`) only when authorized and tested.
   Real payments are not enabled by merely deploying this code.

### Settlement and operations
- The server creates a unique stored invoice before generating its SCI link;
  prices/amounts are represented in integer kopecks, and recent duplicate
  create requests reuse the same pending invoice.
- Signed POST callbacks are checked against the second secret, merchant ID,
  original invoice and exact amount. Settlement and balance history are
  written together in one SQLite transaction. Valid duplicate callbacks return
  `YES` without any new credit; invalid/unknown callbacks never credit funds.
- The admin and buyer receive best-effort confirmation in Telegram; the payment
  ledger and balance history are authoritative. Refresh the profile or use
  the bot's Check payment button. Pending invoices are not manually approved
  using the old top-up request buttons.
- Test invoices remain non-crediting even after a restart. Disable new
  invoices with `DUCKGO_ENABLED=0`; outstanding live invoices can still settle
  if valid and live mode/credentials remain configured. Do not rotate credentials
  or switch the provider into test mode while there are open live invoices.
- The payment audit ledger survives statistics reset to prevent replay.
  Reset is refused while pending live invoices exist; reconcile open invoices
  with the provider before resetting. Reconcile unmatched or duplicate provider
  transactions manually; no automatic withdrawal or refund is implemented.
- Public Telegram rules require Stars for digital goods sold within Telegram;
  verify the project's permission before enabling real external payments.

## Диагностика запуска Mini App

Если Telegram показывает пустой экран, сначала откройте значение
`WEBAPP_URL` с путём `/health` в обычном браузере: например,
`https://deadshop.bothost.tech/health`. Ответ `{"ok":true,"version":"..."}`
подтверждает, что сервер доступен и показывает версию запущенного кода.
Ошибка шлюза или таймаут означают, что сначала нужно проверить работу
контейнера, домен и порт в панели Bothost. Не удаляйте базу данных.
Сервер слушает переданный Bothost `PORT` на `0.0.0.0`, а запись
`Mini App web server started` появляется только после успешного запуска.

Если health работает, но Mini App не открывается, закройте его и откройте
новой кнопкой из команды `/app`. Telegram SDK загружается неблокирующим
способом; при недоступности SDK или API появляется понятная ошибка и кнопка
повторной загрузки. Сроки ожидания ограничены, авторизация остаётся обязательной.

### Shop operations
- Admin → Работа: open, high load or technical break; the last blocks new checkouts in both interfaces. Existing orders can still be managed.
- MËPTB EXPRESS: disabled until the admin enables it and sets a positive RUB fee. Optional priority in the order queue, not a delivery-time guarantee. Fee is refunded on cancellation, and excluded from referral rewards.
- Tracking: order owner can inspect status history in both interfaces; only known timestamps are migrated.
- Product requests: both interfaces accept requests, with a limit of three per user per 24 hours; admin → Запросы can plan or close them. No purchase or payment is created.
