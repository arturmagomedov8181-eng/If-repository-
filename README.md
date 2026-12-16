# ИФ — бот и Mini App лиги (лёгкая версия, 5 файлов)

Файлы кладите в одну папку (в корень репозитория):
`main.py`, `index.html`, `requirements.txt`, `.env.example`, `.gitignore`.

## Локально
```bash
pip install -r requirements.txt
cp .env.example .env     # заполните BOT_TOKEN, WEBAPP_URL, ADMIN_IDS
python main.py --seed    # демо-данные (по желанию; --force пересоздаёт базу)
python main.py           # запуск бота и сайта
```
Mini App работает только по HTTPS: для проверки используйте `cloudflared tunnel --url http://localhost:8000` или ngrok и впишите адрес в `WEBAPP_URL`.
Отладка в браузере без Telegram: `DEV_SKIP_AUTH=1` (в проде — 0).

## GitHub
В репозитории: Add file → Upload files → перетащите 5 файлов → Commit. (`.env` не загружайте.)

## BotHost
1. Проект на Python 3.11, подключите репозиторий.
2. Установка: `pip install -r requirements.txt`, запуск: `python main.py`.
3. Переменные: `BOT_TOKEN`, `ADMIN_IDS`, `WEBAPP_URL` (домен проекта, https, без `/` в конце), `CHANNEL_ID` (по желанию), `PORT` если требует хостинг.
4. Демо-данные: в консоли хостинга `python main.py --seed`.
5. Папка `data/` создаётся сама — держите её на постоянном диске.
6. В боте: `/start`, `/admin`.
(Названия пунктов в панели BotHost могут отличаться.)
