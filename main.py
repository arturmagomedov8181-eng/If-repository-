"""ИФ — Telegram-бот и Mini App лиги. Запуск: python main.py  |  демо-данные: python main.py --seed [--force]"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import sys
import time
import uvicorn
from aiogram import Bot
from aiogram import Bot, Dispatcher
from aiogram import Router
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
from aiogram.types import MenuButtonWebApp, WebAppInfo
from collections.abc import AsyncIterator
from datetime import datetime
from datetime import datetime, timezone
from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException
from fastapi import Depends, Header, HTTPException
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.responses import JSONResponse
from html import escape
from pathlib import Path
from pydantic import BaseModel, Field
from sqlalchemy import BigInteger, DateTime, Float, ForeignKey, Integer, String
from sqlalchemy import delete, func, or_, select
from sqlalchemy import delete, func, select
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from typing import Literal
from urllib.parse import parse_qsl

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # python-dotenv необязателен
    pass

# ============================== КОНФИГ ==============================
class config:
    """Настройки из переменных окружения (.env)."""
    BASE_DIR = Path(__file__).resolve().parent
    INDEX_FILE = BASE_DIR / "index.html"


    def _parse_ids(raw: str) -> set[int]:
        """Разбирает строку '1,2,3' в множество целых Telegram ID."""
        ids: set[int] = set()
        for part in raw.split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                ids.add(int(part))
        return ids


    BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
    WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
    ADMIN_IDS = _parse_ids(os.getenv("ADMIN_IDS", ""))
    DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///data/if.db").strip()
    PORT = int(os.getenv("PORT", "8000"))

    _channel = os.getenv("CHANNEL_ID", "").strip()
    # Канал может быть задан числом (-100...) или юзернеймом (@name)
    CHANNEL_ID = (int(_channel) if _channel.lstrip("-").isdigit() else _channel) or None

    # Отладочный режим без Telegram (только локально!)
    DEV_SKIP_AUTH = os.getenv("DEV_SKIP_AUTH", "0") == "1"


# ============================== MODELS ==============================
def utcnow() -> datetime:
    """Текущее время UTC без tzinfo (так хранится в SQLite)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Team(Base):
    __tablename__ = "teams"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    logo_url: Mapped[str] = mapped_column(String(500), default="")
    manager_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    budget: Mapped[float] = mapped_column(Float, default=0)


class Player(Base):
    __tablename__ = "players"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    position: Mapped[str] = mapped_column(String(3))  # ВРТ / ЗАЩ / ПЗ / НАП
    rating: Mapped[int] = mapped_column(Integer, default=70)
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id"), nullable=True)
    value: Mapped[float] = mapped_column(Float, default=0)


class Match(Base):
    __tablename__ = "matches"

    id: Mapped[int] = mapped_column(primary_key=True)
    tour: Mapped[int] = mapped_column(Integer, default=1)
    date: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    home_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    away_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    home_score: Mapped[int] = mapped_column(Integer, default=0)
    away_score: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(10), default="scheduled")  # scheduled / live / finished


class MatchEvent(Base):
    __tablename__ = "match_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"))
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id"))
    type: Mapped[str] = mapped_column(String(10))  # goal / assist / yellow / red
    minute: Mapped[int] = mapped_column(Integer, default=0)


class Lineup(Base):
    __tablename__ = "lineups"

    id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id"))
    is_starter: Mapped[bool] = mapped_column(default=False)


class Transfer(Base):
    __tablename__ = "transfers"

    id: Mapped[int] = mapped_column(primary_key=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id"))
    from_team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id"), nullable=True)
    to_team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    price: Mapped[float] = mapped_column(Float, default=0)
    date: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    status: Mapped[str] = mapped_column(String(10), default="pending")  # pending / approved / rejected


class BudgetLog(Base):
    __tablename__ = "budget_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    amount: Mapped[float] = mapped_column(Float)
    reason: Mapped[str] = mapped_column(String(300), default="")
    date: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ============================== DB ==============================
def _ensure_sqlite_dir() -> None:
    """Создаёт папку для файла SQLite, если её ещё нет."""
    url = make_url(config.DATABASE_URL)
    if url.get_backend_name() == "sqlite" and url.database and url.database != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(url.database)), exist_ok=True)


_ensure_sqlite_dir()
engine = create_async_engine(config.DATABASE_URL, echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def init_db() -> None:
    """Создаёт таблицы, если их нет."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def get_session() -> AsyncIterator[AsyncSession]:
    """Зависимость FastAPI: сессия БД на время запроса."""
    async with SessionLocal() as session:
        yield session


# ============================== API/SECURITY ==============================
def validate_init_data(init_data: str, bot_token: str, max_age: int = 86400) -> dict | None:
    """Возвращает данные пользователя, если подпись верна, иначе None.

    Алгоритм из документации Telegram:
    secret = HMAC_SHA256("WebAppData", bot_token)
    hash   = HMAC_SHA256(secret, data_check_string)
    """
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None

    received_hash = pairs.pop("hash", None)
    if not received_hash:
        return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calculated = hmac.new(secret, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        return None

    # Защита от повторного использования старых данных
    try:
        auth_date = int(pairs.get("auth_date", "0"))
    except ValueError:
        return None
    if max_age and time.time() - auth_date > max_age:
        return None

    try:
        user = json.loads(pairs.get("user", "null"))
    except json.JSONDecodeError:
        return None
    if not isinstance(user, dict) or "id" not in user:
        return None
    return user


async def get_current_user(
    x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
) -> dict:
    """Зависимость: любой пользователь Telegram с корректной подписью."""
    if config.DEV_SKIP_AUTH:  # только для локальной отладки
        return {"id": next(iter(config.ADMIN_IDS), 0), "first_name": "Dev"}
    user = validate_init_data(x_telegram_init_data or "", config.BOT_TOKEN)
    if user is None:
        raise HTTPException(status_code=401, detail="Откройте приложение через Telegram")
    return user


async def require_admin(user: dict = Depends(get_current_user)) -> dict:
    """Зависимость: только пользователи из ADMIN_IDS."""
    if user["id"] not in config.ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Только для администраторов")
    return user


# ============================== API/SCHEMAS ==============================
Position = Literal["ВРТ", "ЗАЩ", "ПЗ", "НАП"]
MatchStatus = Literal["scheduled", "live", "finished"]
EventType = Literal["goal", "assist", "yellow", "red"]


class TeamIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    logo_url: str = Field(default="", max_length=500)
    manager_tg_id: int | None = None
    budget: float = 0


class PlayerIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    position: Position
    rating: int = Field(default=70, ge=1, le=99)
    team_id: int | None = None
    value: float = Field(default=0, ge=0)


class MatchIn(BaseModel):
    tour: int = Field(ge=1)
    date: datetime
    home_id: int
    away_id: int
    home_score: int = Field(default=0, ge=0)
    away_score: int = Field(default=0, ge=0)
    status: MatchStatus = "scheduled"


class MatchUpdate(BaseModel):
    tour: int | None = Field(default=None, ge=1)
    date: datetime | None = None
    home_id: int | None = None
    away_id: int | None = None
    home_score: int | None = Field(default=None, ge=0)
    away_score: int | None = Field(default=None, ge=0)
    status: MatchStatus | None = None


class EventIn(BaseModel):
    player_id: int
    type: EventType
    minute: int = Field(default=0, ge=0, le=130)


class BudgetAdjust(BaseModel):
    amount: float
    reason: str = Field(default="Корректировка администратором", max_length=300)


class TransferIn(BaseModel):
    player_id: int
    to_team_id: int
    price: float = Field(ge=0)


class LineupIn(BaseModel):
    starters: list[int] = []
    bench: list[int] = []


# ============================== API/SERVICES ==============================
POSITIONS = ["ВРТ", "ЗАЩ", "ПЗ", "НАП"]


class ServiceError(Exception):
    """Ошибка бизнес-логики (превращается в HTTP 400)."""


def iso(dt: datetime | None) -> str | None:
    """Дата в ISO с 'Z' (время хранится в UTC)."""
    return dt.isoformat() + "Z" if dt else None


# ---------------------------------------------------------------- рейтинги
def calc_player_rating(base: int, goals: int, assists: int, yellow: int, red: int) -> float:
    """ФОРМУЛА РЕЙТИНГА ИГРОКА — меняйте её здесь.

    Итог = базовый рейтинг + бонусы за действия, ограничен диапазоном 1..99.
    """
    bonus = goals * 0.5 + assists * 0.3 - yellow * 0.2 - red * 1.0
    return round(max(1.0, min(99.0, base + bonus)), 1)


def calc_team_rating(player_ratings: list[float], points: int) -> float:
    """Рейтинг команды: средний рейтинг 11 сильнейших игроков + 0.2 за каждое очко."""
    top = sorted(player_ratings, reverse=True)[:11]
    if not top:
        return 0.0
    return round(sum(top) / len(top) + points * 0.2, 1)


# ---------------------------------------------------------------- выборки
async def load_teams(session: AsyncSession) -> dict[int, Team]:
    return {t.id: t for t in await session.scalars(select(Team))}


def serialize_match(m: Match, teams: dict[int, Team]) -> dict:
    h, a = teams.get(m.home_id), teams.get(m.away_id)
    return {
        "id": m.id,
        "tour": m.tour,
        "date": iso(m.date),
        "status": m.status,
        "home_id": m.home_id,
        "away_id": m.away_id,
        "home_name": h.name if h else "?",
        "away_name": a.name if a else "?",
        "home_logo": h.logo_url if h else "",
        "away_logo": a.logo_url if a else "",
        "home_score": m.home_score,
        "away_score": m.away_score,
    }


async def build_standings(session: AsyncSession) -> list[dict]:
    """Турнирная таблица, пересчитывается из завершённых матчей (3/1/0)."""
    teams = await load_teams(session)
    rows = {
        t.id: {
            "team_id": t.id, "name": t.name, "logo_url": t.logo_url,
            "played": 0, "won": 0, "drawn": 0, "lost": 0,
            "gf": 0, "ga": 0, "diff": 0, "points": 0,
        }
        for t in teams.values()
    }
    finished = await session.scalars(select(Match).where(Match.status == "finished"))
    for m in finished:
        home, away = rows.get(m.home_id), rows.get(m.away_id)
        if not home or not away:
            continue
        for row, gf, ga in ((home, m.home_score, m.away_score), (away, m.away_score, m.home_score)):
            row["played"] += 1
            row["gf"] += gf
            row["ga"] += ga
            if gf > ga:
                row["won"] += 1
                row["points"] += 3
            elif gf == ga:
                row["drawn"] += 1
                row["points"] += 1
            else:
                row["lost"] += 1
    for row in rows.values():
        row["diff"] = row["gf"] - row["ga"]
    table = sorted(rows.values(), key=lambda r: (-r["points"], -r["diff"], -r["gf"], r["name"]))
    for place, row in enumerate(table, 1):
        row["place"] = place
    return table


async def player_stats(session: AsyncSession) -> dict[int, dict]:
    """Количество голов, ассистов и карточек по игрокам."""
    stats: dict[int, dict] = {}
    q = select(MatchEvent.player_id, MatchEvent.type, func.count()).group_by(
        MatchEvent.player_id, MatchEvent.type
    )
    for player_id, etype, cnt in (await session.execute(q)).all():
        s = stats.setdefault(player_id, {"goal": 0, "assist": 0, "yellow": 0, "red": 0})
        s[etype] = cnt
    return stats


async def build_player_ratings(session: AsyncSession) -> list[dict]:
    teams = await load_teams(session)
    stats = await player_stats(session)
    result = []
    for p in await session.scalars(select(Player)):
        s = stats.get(p.id, {})
        goals, assists = s.get("goal", 0), s.get("assist", 0)
        yellow, red = s.get("yellow", 0), s.get("red", 0)
        team = teams.get(p.team_id) if p.team_id else None
        result.append({
            "id": p.id, "name": p.name, "position": p.position,
            "team_id": p.team_id, "team_name": team.name if team else "Свободный агент",
            "team_logo": team.logo_url if team else "",
            "base_rating": p.rating, "value": p.value,
            "rating": calc_player_rating(p.rating, goals, assists, yellow, red),
            "goals": goals, "assists": assists, "yellow": yellow, "red": red,
        })
    return result


async def build_team_ratings(session: AsyncSession) -> list[dict]:
    standings = {r["team_id"]: r for r in await build_standings(session)}
    by_team: dict[int, list[float]] = {}
    for p in await build_player_ratings(session):
        if p["team_id"]:
            by_team.setdefault(p["team_id"], []).append(p["rating"])
    result = []
    for team_id, row in standings.items():
        ratings = by_team.get(team_id, [])
        result.append({
            "team_id": team_id, "name": row["name"], "logo_url": row["logo_url"],
            "points": row["points"], "players": len(ratings),
            "rating": calc_team_rating(ratings, row["points"]),
        })
    result.sort(key=lambda r: (-r["rating"], r["name"]))
    for place, r in enumerate(result, 1):
        r["place"] = place
    return result


async def serialize_transfers(session: AsyncSession, rows: list[Transfer]) -> list[dict]:
    teams = await load_teams(session)
    players = {p.id: p for p in await session.scalars(select(Player))}
    out = []
    for t in rows:
        p = players.get(t.player_id)
        fr, to = teams.get(t.from_team_id), teams.get(t.to_team_id)
        out.append({
            "id": t.id, "player_id": t.player_id,
            "player_name": p.name if p else "Игрок удалён",
            "position": p.position if p else "",
            "from_team_id": t.from_team_id,
            "from_team": fr.name if fr else "Свободный агент",
            "to_team_id": t.to_team_id, "to_team": to.name if to else "?",
            "price": t.price, "date": iso(t.date), "status": t.status,
        })
    return out


# ---------------------------------------------------------------- трансферы
async def do_approve_transfer(session: AsyncSession, tr: Transfer) -> None:
    """Одобрение трансфера: проверка бюджета, расчёты, смена команды, лог.

    Коммит выполняет вызывающий код.
    """
    if tr.status != "pending":
        raise ServiceError("Трансфер уже обработан")
    player = await session.get(Player, tr.player_id)
    buyer = await session.get(Team, tr.to_team_id)
    if player is None or buyer is None:
        raise ServiceError("Игрок или команда-покупатель не найдены")
    if player.team_id != tr.from_team_id:
        raise ServiceError("Игрок уже сменил команду — заявка устарела")
    if player.team_id == buyer.id:
        raise ServiceError("Игрок уже играет за эту команду")
    if buyer.budget < tr.price:
        raise ServiceError(
            f"Недостаточно средств у «{buyer.name}»: нужно {tr.price:g}, есть {buyer.budget:g}"
        )

    seller = await session.get(Team, tr.from_team_id) if tr.from_team_id else None

    buyer.budget = round(buyer.budget - tr.price, 2)
    session.add(BudgetLog(team_id=buyer.id, amount=-tr.price, reason=f"Трансфер: покупка {player.name}"))
    if seller:
        seller.budget = round(seller.budget + tr.price, 2)
        session.add(BudgetLog(team_id=seller.id, amount=tr.price, reason=f"Трансфер: продажа {player.name}"))

    player.team_id = buyer.id
    # Игрок покидает старую команду — убираем его из составов
    await session.execute(delete(Lineup).where(Lineup.player_id == player.id))
    tr.status = "approved"
    tr.date = utcnow()


# ---------------------------------------------------------------- тексты для канала
async def match_finished_text(session: AsyncSession, m: Match) -> str:
    teams = await load_teams(session)
    h, a = teams.get(m.home_id), teams.get(m.away_id)
    lines = [
        f"🏁 <b>Матч завершён · Тур {m.tour}</b>",
        "",
        f"<b>{escape(h.name if h else '?')} {m.home_score}:{m.away_score} {escape(a.name if a else '?')}</b>",
    ]
    q = (
        select(MatchEvent.minute, Player.name)
        .join(Player, Player.id == MatchEvent.player_id)
        .where(MatchEvent.match_id == m.id, MatchEvent.type == "goal")
        .order_by(MatchEvent.minute, MatchEvent.id)
    )
    goals = (await session.execute(q)).all()
    if goals:
        lines.append("")
        lines += [f"⚽ {minute}' {escape(name)}" for minute, name in goals]
    return "\n".join(lines)


async def transfer_text(session: AsyncSession, tr: Transfer) -> str:
    d = (await serialize_transfers(session, [tr]))[0]
    return (
        "🔄 <b>Новый трансфер</b>\n\n"
        f"{escape(d['player_name'])} ({d['position']})\n"
        f"{escape(d['from_team'])} ➜ <b>{escape(d['to_team'])}</b>\n"
        f"💰 Сумма: {d['price']:g}"
    )


# ============================== BOT/NOTIFY ==============================
log = logging.getLogger(__name__)
_bot: Bot | None = None


def set_bot(bot: Bot) -> None:
    """Запоминает экземпляр бота (вызывается из main.py)."""
    global _bot
    _bot = bot


async def notify_channel(text: str) -> None:
    """Отправляет текст в канал. Если CHANNEL_ID не задан — ничего не делает.

    Ошибки отправки только логируются и не ломают ответ API.
    """
    if _bot is None or not config.CHANNEL_ID:
        return
    try:
        await _bot.send_message(config.CHANNEL_ID, text, parse_mode="HTML", disable_web_page_preview=True)
    except Exception:  # noqa: BLE001
        log.exception("Не удалось отправить сообщение в канал")


# ============================== BOT/HANDLERS ==============================
bot_router = Router()


def _url(admin: bool = False) -> str:
    """Адрес Mini App; для админ-панели добавляется параметр ?admin=1."""
    if not admin:
        return config.WEBAPP_URL
    sep = "&" if "?" in config.WEBAPP_URL else "?"
    return f"{config.WEBAPP_URL}{sep}admin=1"


@bot_router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⚽ Открыть ИФ", web_app=WebAppInfo(url=_url()))]]
    )
    await message.answer(
        "Привет! Это бот футбольной лиги <b>«ИФ»</b>.\n\n"
        "Таблица, матчи, составы, рейтинги, бюджеты и трансферы — всё в одном приложении.",
        reply_markup=kb,
        parse_mode="HTML",
    )


@bot_router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not message.from_user or message.from_user.id not in config.ADMIN_IDS:
        await message.answer("⛔ Команда доступна только администраторам.")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🛠 Админ-панель", web_app=WebAppInfo(url=_url(admin=True)))]]
    )
    await message.answer("Админ-панель лиги:", reply_markup=kb)


# ============================== API/ROUTES ==============================
router = APIRouter(prefix="/api")
public = APIRouter(dependencies=[Depends(get_current_user)])  # чтение — любому пользователю Telegram
admin = APIRouter(dependencies=[Depends(require_admin)])  # запись — только админам


# ---------------------------------------------------------------- помощники
async def get_or_404(session: AsyncSession, model, obj_id: int, what: str):
    obj = await session.get(model, obj_id)
    if obj is None:
        raise HTTPException(404, f"{what} не найден(а)")
    return obj


def naive_utc(dt: datetime) -> datetime:
    """Приводит дату к UTC без tzinfo (как хранится в БД)."""
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def team_dict(t: Team, with_manager: bool = False) -> dict:
    d = {"id": t.id, "name": t.name, "logo_url": t.logo_url, "budget": t.budget}
    if with_manager:
        d["manager_tg_id"] = t.manager_tg_id
    return d


def is_admin(user: dict) -> bool:
    return user["id"] in config.ADMIN_IDS


# ================================================================ ЧТЕНИЕ
@public.get("/me")
async def me(user: dict = Depends(get_current_user)):
    name = " ".join(filter(None, [user.get("first_name"), user.get("last_name")])) or user.get("username", "")
    return {"id": user["id"], "name": name, "is_admin": is_admin(user)}


@public.get("/standings")
async def standings(session: AsyncSession = Depends(get_session)):
    return await build_standings(session)


@public.get("/tours")
async def tours(session: AsyncSession = Depends(get_session)):
    """Список туров и «текущий» тур (первый с незавершёнными матчами)."""
    all_tours = list(await session.scalars(select(Match.tour).distinct().order_by(Match.tour)))
    current = await session.scalar(select(func.min(Match.tour)).where(Match.status != "finished"))
    if current is None and all_tours:
        current = all_tours[-1]
    return {"tours": all_tours, "current": current}


@public.get("/matches")
async def list_matches(tour: int | None = None, session: AsyncSession = Depends(get_session)):
    q = select(Match).order_by(Match.tour, Match.date, Match.id)
    if tour is not None:
        q = q.where(Match.tour == tour)
    teams = await load_teams(session)
    return [serialize_match(m, teams) for m in await session.scalars(q)]


@public.get("/matches/{match_id}")
async def get_match(match_id: int, session: AsyncSession = Depends(get_session)):
    m = await get_or_404(session, Match, match_id, "Матч")
    teams = await load_teams(session)
    data = serialize_match(m, teams)
    q = (
        select(MatchEvent, Player.name, Player.team_id)
        .join(Player, Player.id == MatchEvent.player_id, isouter=True)
        .where(MatchEvent.match_id == match_id)
        .order_by(MatchEvent.minute, MatchEvent.id)
    )
    data["events"] = [
        {
            "id": e.id, "type": e.type, "minute": e.minute, "player_id": e.player_id,
            "player_name": name or "Игрок удалён", "team_id": team_id,
        }
        for e, name, team_id in (await session.execute(q)).all()
    ]
    return data


@public.get("/teams")
async def list_teams(session: AsyncSession = Depends(get_session), user: dict = Depends(get_current_user)):
    teams = list(await session.scalars(select(Team).order_by(Team.name)))
    counts = dict((await session.execute(select(Player.team_id, func.count()).group_by(Player.team_id))).all())
    out = []
    for t in teams:
        d = team_dict(t, with_manager=is_admin(user))
        d["players_count"] = counts.get(t.id, 0)
        out.append(d)
    return out


@public.get("/teams/{team_id}/lineup")
async def team_lineup(team_id: int, session: AsyncSession = Depends(get_session)):
    team = await get_or_404(session, Team, team_id, "Команда")
    starters = set(await session.scalars(
        select(Lineup.player_id).where(Lineup.team_id == team_id, Lineup.is_starter.is_(True))
    ))
    players = list(await session.scalars(select(Player).where(Player.team_id == team_id)))
    order = {p: i for i, p in enumerate(POSITIONS)}
    players.sort(key=lambda p: (order.get(p.position, 9), -p.rating, p.name))
    return {
        "team": team_dict(team),
        "players": [
            {"id": p.id, "name": p.name, "position": p.position, "rating": p.rating,
             "value": p.value, "is_starter": p.id in starters}
            for p in players
        ],
    }


@public.get("/ratings/players")
async def ratings_players(sort: str = "rating", limit: int = 50, session: AsyncSession = Depends(get_session)):
    if sort not in ("rating", "goals", "assists"):
        raise HTTPException(400, "sort: rating | goals | assists")
    rows = await build_player_ratings(session)
    if sort in ("goals", "assists"):
        rows = [r for r in rows if r[sort] > 0]
    rows.sort(key=lambda r: (-r[sort], -r["rating"], r["name"]))
    return rows[: max(1, min(limit, 2000))]


@public.get("/ratings/teams")
async def ratings_teams(session: AsyncSession = Depends(get_session)):
    return await build_team_ratings(session)


@public.get("/budgets")
async def budgets(team_id: int | None = None, session: AsyncSession = Depends(get_session)):
    teams = await load_teams(session)
    q = select(BudgetLog).order_by(BudgetLog.date.desc(), BudgetLog.id.desc()).limit(100)
    if team_id is not None:
        q = q.where(BudgetLog.team_id == team_id)
    logs = [
        {
            "id": l.id, "team_id": l.team_id,
            "team_name": teams[l.team_id].name if l.team_id in teams else "?",
            "amount": l.amount, "reason": l.reason, "date": iso(l.date),
        }
        for l in await session.scalars(q)
    ]
    return {
        "teams": [team_dict(t) for t in sorted(teams.values(), key=lambda t: -t.budget)],
        "log": logs,
    }


@public.get("/transfers")
async def list_transfers(
    status: str | None = None,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(get_current_user),
):
    """Лента трансферов. Обычным пользователям — только одобренные."""
    wanted = status if (status in ("pending", "approved", "rejected") and is_admin(user)) else "approved"
    q = select(Transfer).where(Transfer.status == wanted).order_by(Transfer.date.desc(), Transfer.id.desc())
    return await serialize_transfers(session, list(await session.scalars(q)))


@public.post("/transfers")
async def create_transfer(
    data: TransferIn,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(get_current_user),
):
    """Заявка на трансфер: админ или менеджер команды-покупателя."""
    buyer = await get_or_404(session, Team, data.to_team_id, "Команда-покупатель")
    if not is_admin(user) and buyer.manager_tg_id != user["id"]:
        raise HTTPException(403, "Заявку может создать админ или менеджер покупающей команды")
    player = await get_or_404(session, Player, data.player_id, "Игрок")
    if player.team_id == buyer.id:
        raise HTTPException(400, "Игрок уже играет за эту команду")
    tr = Transfer(player_id=player.id, from_team_id=player.team_id, to_team_id=buyer.id,
                  price=data.price, status="pending")
    session.add(tr)
    await session.commit()
    return (await serialize_transfers(session, [tr]))[0]


# ================================================================ АДМИНИСТРИРОВАНИЕ
# ---- команды
@admin.post("/teams")
async def create_team(data: TeamIn, session: AsyncSession = Depends(get_session)):
    if await session.scalar(select(Team).where(Team.name == data.name)):
        raise HTTPException(400, "Команда с таким названием уже есть")
    team = Team(**data.model_dump())
    session.add(team)
    await session.flush()
    if team.budget:
        session.add(BudgetLog(team_id=team.id, amount=team.budget, reason="Стартовый бюджет"))
    await session.commit()
    return team_dict(team, with_manager=True)


@admin.put("/teams/{team_id}")
async def update_team(team_id: int, data: TeamIn, session: AsyncSession = Depends(get_session)):
    team = await get_or_404(session, Team, team_id, "Команда")
    clash = await session.scalar(select(Team).where(Team.name == data.name, Team.id != team_id))
    if clash:
        raise HTTPException(400, "Команда с таким названием уже есть")
    delta = round(data.budget - team.budget, 2)
    team.name, team.logo_url, team.manager_tg_id = data.name, data.logo_url, data.manager_tg_id
    if delta:
        team.budget = data.budget
        session.add(BudgetLog(team_id=team.id, amount=delta, reason="Правка бюджета администратором"))
    await session.commit()
    return team_dict(team, with_manager=True)


@admin.delete("/teams/{team_id}")
async def delete_team(team_id: int, session: AsyncSession = Depends(get_session)):
    team = await get_or_404(session, Team, team_id, "Команда")
    has_matches = await session.scalar(
        select(func.count()).select_from(Match).where(or_(Match.home_id == team_id, Match.away_id == team_id))
    )
    if has_matches:
        raise HTTPException(400, "Нельзя удалить команду, у которой есть матчи. Сначала удалите матчи")
    for p in await session.scalars(select(Player).where(Player.team_id == team_id)):
        p.team_id = None  # игроки становятся свободными агентами
    await session.execute(delete(Lineup).where(Lineup.team_id == team_id))
    await session.execute(delete(BudgetLog).where(BudgetLog.team_id == team_id))
    await session.execute(delete(Transfer).where(or_(Transfer.from_team_id == team_id, Transfer.to_team_id == team_id)))
    await session.delete(team)
    await session.commit()
    return {"ok": True}


@admin.post("/teams/{team_id}/budget")
async def adjust_budget(team_id: int, data: BudgetAdjust, session: AsyncSession = Depends(get_session)):
    """Изменение бюджета на сумму (может быть отрицательной) с записью в журнал."""
    team = await get_or_404(session, Team, team_id, "Команда")
    new_budget = round(team.budget + data.amount, 2)
    if new_budget < 0:
        raise HTTPException(400, "Бюджет не может стать отрицательным")
    team.budget = new_budget
    session.add(BudgetLog(team_id=team.id, amount=data.amount, reason=data.reason))
    await session.commit()
    return team_dict(team)


@admin.put("/teams/{team_id}/lineup")
async def set_lineup(team_id: int, data: LineupIn, session: AsyncSession = Depends(get_session)):
    """Задаёт стартовый состав и запас команды."""
    await get_or_404(session, Team, team_id, "Команда")
    ids = set(data.starters) | set(data.bench)
    if ids:
        found = set(await session.scalars(select(Player.id).where(Player.id.in_(ids), Player.team_id == team_id)))
        if found != ids:
            raise HTTPException(400, "Некоторые игроки не принадлежат этой команде")
    await session.execute(delete(Lineup).where(Lineup.team_id == team_id))
    starters = set(data.starters)
    for pid in starters:
        session.add(Lineup(team_id=team_id, player_id=pid, is_starter=True))
    for pid in set(data.bench) - starters:
        session.add(Lineup(team_id=team_id, player_id=pid, is_starter=False))
    await session.commit()
    return {"ok": True}


# ---- игроки
async def _check_team(session: AsyncSession, team_id: int | None) -> None:
    if team_id is not None:
        await get_or_404(session, Team, team_id, "Команда")


@admin.post("/players")
async def create_player(data: PlayerIn, session: AsyncSession = Depends(get_session)):
    await _check_team(session, data.team_id)
    player = Player(**data.model_dump())
    session.add(player)
    await session.commit()
    return {"id": player.id, "name": player.name}


@admin.put("/players/{player_id}")
async def update_player(player_id: int, data: PlayerIn, session: AsyncSession = Depends(get_session)):
    player = await get_or_404(session, Player, player_id, "Игрок")
    await _check_team(session, data.team_id)
    if player.team_id != data.team_id:
        await session.execute(delete(Lineup).where(Lineup.player_id == player_id))
    for key, value in data.model_dump().items():
        setattr(player, key, value)
    await session.commit()
    return {"id": player.id, "name": player.name}


@admin.delete("/players/{player_id}")
async def delete_player(player_id: int, session: AsyncSession = Depends(get_session)):
    player = await get_or_404(session, Player, player_id, "Игрок")
    await session.execute(delete(Lineup).where(Lineup.player_id == player_id))
    await session.execute(delete(MatchEvent).where(MatchEvent.player_id == player_id))
    await session.execute(delete(Transfer).where(Transfer.player_id == player_id))
    await session.delete(player)
    await session.commit()
    return {"ok": True}
# ---- матчи
@admin.post("/matches")
async def create_match(data: MatchIn, session: AsyncSession = Depends(get_session)):
    if data.home_id == data.away_id:
        raise HTTPException(400, "Команды должны быть разными")
    await get_or_404(session, Team, data.home_id, "Команда хозяев")
    await get_or_404(session, Team, data.away_id, "Команда гостей")
    values = data.model_dump()
    values["date"] = naive_utc(data.date)
    match = Match(**values)
    session.add(match)
    await session.commit()
    if match.status == "finished":
        await notify_channel(await match_finished_text(session, match))
    return {"id": match.id}


@admin.put("/matches/{match_id}")
async def update_match(match_id: int, data: MatchUpdate, session: AsyncSession = Depends(get_session)):
    """Правка матча: перенос, ввод счёта, смена статуса."""
    match = await get_or_404(session, Match, match_id, "Матч")
    was_finished = match.status == "finished"
    changes = data.model_dump(exclude_unset=True)
    if "date" in changes and changes["date"] is not None:
        changes["date"] = naive_utc(changes["date"])
    for key, value in changes.items():
        if value is not None:
            setattr(match, key, value)
    if match.home_id == match.away_id:
        raise HTTPException(400, "Команды должны быть разными")
    await get_or_404(session, Team, match.home_id, "Команда хозяев")
    await get_or_404(session, Team, match.away_id, "Команда гостей")
    await session.commit()
    if match.status == "finished" and not was_finished:
        await notify_channel(await match_finished_text(session, match))
    return {"ok": True}


@admin.delete("/matches/{match_id}")
async def delete_match(match_id: int, session: AsyncSession = Depends(get_session)):
    match = await get_or_404(session, Match, match_id, "Матч")
    await session.execute(delete(MatchEvent).where(MatchEvent.match_id == match_id))
    await session.delete(match)
    await session.commit()
    return {"ok": True}


@admin.post("/matches/{match_id}/events")
async def add_event(match_id: int, data: EventIn, session: AsyncSession = Depends(get_session)):
    await get_or_404(session, Match, match_id, "Матч")
    await get_or_404(session, Player, data.player_id, "Игрок")
    event = MatchEvent(match_id=match_id, **data.model_dump())
    session.add(event)
    await session.commit()
    return {"id": event.id}


@admin.delete("/events/{event_id}")
async def delete_event(event_id: int, session: AsyncSession = Depends(get_session)):
    event = await get_or_404(session, MatchEvent, event_id, "Событие")
    await session.delete(event)
    await session.commit()
    return {"ok": True}


# ---- трансферы
@admin.post("/transfers/{transfer_id}/approve")
async def approve_transfer(transfer_id: int, session: AsyncSession = Depends(get_session)):
    tr = await get_or_404(session, Transfer, transfer_id, "Трансфер")
    await do_approve_transfer(session, tr)  # ServiceError -> HTTP 400
    await session.commit()
    await notify_channel(await transfer_text(session, tr))
    return {"ok": True}


@admin.post("/transfers/{transfer_id}/reject")
async def reject_transfer(transfer_id: int, session: AsyncSession = Depends(get_session)):
    tr = await get_or_404(session, Transfer, transfer_id, "Трансфер")
    if tr.status != "pending":
        raise HTTPException(400, "Трансфер уже обработан")
    tr.status = "rejected"
    await session.commit()
    return {"ok": True}


router.include_router(public)
router.include_router(admin)


# ============================== MAIN ==============================
log = logging.getLogger("if")


def create_app() -> FastAPI:
    app = FastAPI(title="ИФ — футбольная лига", docs_url=None, redoc_url=None)

    @app.exception_handler(ServiceError)
    async def service_error_handler(_: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    app.include_router(router)
    # Фронтенд — один файл index.html
    @app.get("/health", include_in_schema=False)
    async def health() -> dict:
        """Проверка, что веб-сервер жив (откройте https://ваш-домен/health)."""
        return {"ok": True}

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(config.INDEX_FILE, headers={"Cache-Control": "no-cache"})
    return app


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if not config.BOT_TOKEN:
        sys.exit("Не задан BOT_TOKEN (см. .env.example)")
    if not config.WEBAPP_URL:
        log.warning("WEBAPP_URL не задан — кнопка Mini App в боте работать не будет")

    await init_db()

    bot = Bot(config.BOT_TOKEN)
    set_bot(bot)
    dp = Dispatcher()
    dp.include_router(bot_router)

    # Кнопка меню (слева от поля ввода) открывает Mini App
    if config.WEBAPP_URL:
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="ИФ", web_app=WebAppInfo(url=config.WEBAPP_URL))
            )
        except Exception:  # noqa: BLE001
            log.exception("Не удалось установить Menu Button")

    await bot.delete_webhook(drop_pending_updates=True)

    log.info("Веб-сервер стартует на 0.0.0.0:%s (WEBAPP_URL=%s)", config.PORT, config.WEBAPP_URL or "не задан")
    server = uvicorn.Server(uvicorn.Config(create_app(), host="0.0.0.0", port=config.PORT, log_level="info"))
    server_task = asyncio.create_task(server.serve())
    polling_task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))

    done, pending = await asyncio.wait({server_task, polling_task}, return_when=asyncio.FIRST_COMPLETED)
    # Если остановился один компонент (Ctrl+C или ошибка) — аккуратно останавливаем второй
    if server_task in pending:
        server.should_exit = True
    for task in pending:
        if task is polling_task:
            task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    await bot.session.close()
    for task in done:
        task.result()  # пробрасываем исключение, если было


# ============================== SEED ==============================
TEAMS = [("Орлы", 80), ("Вулканы", 65), ("Грифоны", 70), ("Титаны", 90), ("Мустанги", 55), ("Ягуары", 75)]
FIRST = ["Артём", "Иван", "Максим", "Дмитрий", "Никита", "Егор", "Андрей", "Кирилл", "Роман", "Павел",
         "Сергей", "Тимур", "Глеб", "Матвей", "Денис", "Олег", "Руслан", "Влад", "Антон", "Лев", "Марк", "Фёдор"]
LAST = ["Орлов", "Волков", "Соколов", "Медведев", "Лебедев", "Зайцев", "Крылов", "Громов", "Беляев", "Ершов",
        "Данилов", "Захаров", "Киселёв", "Мироненко", "Назаров", "Осипов", "Попов", "Ракитин", "Седов", "Тарасов",
        "Устинов", "Фомин", "Харитонов", "Цветков", "Шестаков", "Юдин", "Яковлев", "Борисов", "Власов", "Гусев"]
# 11 игроков: 1 ВРТ, 3 ЗАЩ, 4 ПЗ, 3 НАП
SQUAD = ["ВРТ"] + ["ЗАЩ"] * 3 + ["ПЗ"] * 4 + ["НАП"] * 3
# индексы игроков в старте (8 из 11: ВРТ, 2 ЗАЩ, 3 ПЗ, 2 НАП), остальные — запас
STARTERS = {0, 1, 2, 4, 5, 6, 8, 9}


async def seed(force: bool) -> None:
    if force:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
    await init_db()
    rnd = random.Random(42)

    async with SessionLocal() as s:
        if await s.scalar(select(Team.id).limit(1)):
            print("База уже содержит данные. Используйте --force, чтобы пересоздать.")
            return

        # Команды
        teams = [Team(name=n, budget=b, logo_url="") for n, b in TEAMS]
        s.add_all(teams)
        await s.flush()
        for t in teams:
            s.add(BudgetLog(team_id=t.id, amount=t.budget, reason="Стартовый бюджет"))

        # Игроки (уникальные имена)
        names = [f"{f} {l}" for f in FIRST for l in LAST]
        rnd.shuffle(names)
        by_team: dict[int, list[Player]] = {}
        for t in teams:
            squad = []
            for idx, pos in enumerate(SQUAD):
                rating = rnd.randint(64, 88)
                p = Player(name=names.pop(), position=pos, rating=rating, team_id=t.id,
                           value=round(rating / 20 + rnd.random() * 2, 1))
                squad.append(p)
            s.add_all(squad)
            by_team[t.id] = squad
        await s.flush()
        for t in teams:
            for idx, p in enumerate(by_team[t.id]):
                s.add(Lineup(team_id=t.id, player_id=p.id, is_starter=idx in STARTERS))

        # Матчи: тур 1 — завершён, тур 2 — один идёт, один запланирован
        now = utcnow()
        t = teams
        fixtures = [
            (1, t[0], t[1], 2, 1, "finished", now - timedelta(days=7)),
            (1, t[2], t[3], 0, 3, "finished", now - timedelta(days=7, hours=-2)),
            (1, t[4], t[5], 1, 1, "finished", now - timedelta(days=7, hours=-4)),
            (2, t[1], t[2], 1, 0, "live", now - timedelta(minutes=40)),
            (2, t[3], t[0], 0, 0, "scheduled", now + timedelta(days=2)),
        ]
        for tour, home, away, hs, as_, status, date in fixtures:
            m = Match(tour=tour, date=date, home_id=home.id, away_id=away.id,
                      home_score=hs, away_score=as_, status=status)
            s.add(m)
            await s.flush()
            # События: голы и ассисты согласно счёту, плюс пара карточек
            for team, goals in ((home, hs), (away, as_)):
                attackers = [p for p in by_team[team.id] if p.position in ("ПЗ", "НАП")]
                for minute in sorted(rnd.sample(range(3, 88 if status == "finished" else 40), goals)):
                    scorer = rnd.choice(attackers)
                    s.add(MatchEvent(match_id=m.id, player_id=scorer.id, type="goal", minute=minute))
                    helper = rnd.choice([p for p in by_team[team.id] if p.id != scorer.id and p.position != "ВРТ"])
                    s.add(MatchEvent(match_id=m.id, player_id=helper.id, type="assist", minute=minute))
            if status != "scheduled":
                carded = rnd.choice(by_team[home.id] + by_team[away.id])
                s.add(MatchEvent(match_id=m.id, player_id=carded.id, type="yellow", minute=rnd.randint(10, 35)))
        await s.commit()

        # Два трансфера: один одобряем (через боевую логику), один оставляем в ожидании
        a_player = by_team[t[3].id][8]   # нападающий «Титанов» -> «Мустанги»
        b_player = by_team[t[0].id][5]   # полузащитник «Орлов» -> «Ягуары»
        done = Transfer(player_id=a_player.id, from_team_id=t[3].id, to_team_id=t[4].id,
                        price=round(a_player.value, 1), status="pending")
        wait = Transfer(player_id=b_player.id, from_team_id=t[0].id, to_team_id=t[5].id,
                        price=round(b_player.value, 1), status="pending")
        s.add_all([done, wait])
        await s.flush()
        await do_approve_transfer(s, done)
        await s.commit()

    print("Готово: 6 команд, 66 игроков, 5 матчей, 2 трансфера (1 одобрен, 1 в ожидании).")


if __name__ == "__main__":
    if "--seed" in sys.argv:
        asyncio.run(seed("--force" in sys.argv))
    else:
        try:
            asyncio.run(main())
        except KeyboardInterrupt:
            pass
