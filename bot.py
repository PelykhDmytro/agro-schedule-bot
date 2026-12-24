import asyncio
import csv
import io
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    Message, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import requests
from aiohttp import web

# Токен теперь берётся из переменной окружения BOT_TOKEN (задаётся в Render,
# в Environment → Environment Variables). В коде и на GitHub его быть не должно.
TOKEN = os.environ["BOT_TOKEN"]

# Render запускает контейнер в UTC, а не по киевскому времени — если считать
# "сегодня/завтра" через голый datetime.now(), глубокой ночью (0:00–3:00 по
# Киеву) сервер ещё будет думать, что идёт предыдущий день. Поэтому везде
# используем datetime.now(KYIV) вместо datetime.now().
KYIV = ZoneInfo("Europe/Kyiv")

GROUP_NAME = "А-22"

# Telegram id старости (и любых других админов через запятую) — узнать у
# @userinfobot. Только эти люди смогут добавлять домашние задания.
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x
}

# Хранилище домашних заданий — JSONBin.io (бесплатный внешний JSON-стор).
# Нужно, потому что на бесплатном Render локальные файлы/память не переживают
# сон и редеплой сервиса — а домашка должна сохраняться надолго.
JSONBIN_API_KEY = os.environ.get("JSONBIN_API_KEY")
JSONBIN_BIN_ID = os.environ.get("JSONBIN_BIN_ID")
JSONBIN_BASE = "https://api.jsonbin.io/v3/b"

# Google Classroom — автоматическая подтяжка домашних заданий
CLASSROOM_CLIENT_ID = os.environ.get("CLASSROOM_CLIENT_ID")
CLASSROOM_CLIENT_SECRET = os.environ.get("CLASSROOM_CLIENT_SECRET")
CLASSROOM_REFRESH_TOKEN = os.environ.get("CLASSROOM_REFRESH_TOKEN")
CLASSROOM_SCOPES = [
    "https://www.googleapis.com/auth/classroom.courses.readonly",
    "https://www.googleapis.com/auth/classroom.coursework.me",
    "https://www.googleapis.com/auth/classroom.announcements.readonly",
]

# HOMEWORK[date_str][subject_lower] = текст завдання
HOMEWORK: dict[str, dict[str, str]] = {}

# USERS[user_id_str] = {"name", "username", "first_seen", "last_seen", "count"}
USERS: dict[str, dict] = {}

# Кто подписан на напоминания за 5 минут до пары (user_id как строка)
SUBSCRIBERS: set[str] = set()

# GRADES_SEEN[id_сдачи] = оценка, о которой бот уже сообщил. None — ещё не
# было ни одной проверки (первая проверка только запоминает текущие оценки,
# чтобы не завалить тебя сообщениями про всё, что выставили раньше).
GRADES_SEEN: dict[str, float] | None = None

# Общая обёртка над содержимым бина в JSONBin — храним домашку, статистику
# пользователей и подписки на напоминания вместе, чтобы не заводить много бинов.
BIN_DATA: dict = {"homework": {}, "users": {}, "subscribers": []}

DAY_NAMES = {0: "Понеділок", 1: "Вівторок", 2: "Середа", 3: "Четвер", 4: "П'ятниця", 5: "Субота", 6: "Неділя"}

# ID таблицы замен (кусок ссылки между /d/e/ и /pubhtml)
SUBSTITUTIONS_SHEET_ID = "2PACX-1vQlLOazl1JOcO5xS1-Ryan5BF2lve26w7lRG-hQTk3J48S8uwm8UtvWJmteeCyqVUtxqJVN7RHUc1I-"
SUBSTITUTIONS_CSV_URL = (
    f"https://docs.google.com/spreadsheets/d/e/{SUBSTITUTIONS_SHEET_ID}/pub?gid=0&single=true&output=csv"
)

bot = Bot(token=TOKEN)
dp = Dispatcher()

# REPLACEMENTS[date_str][pair_number] = (_, subject, zoom_link)
# date_str в формате "%d.%m.%Y", как в send_schedule_for_day
REPLACEMENTS: dict[str, dict[int, tuple]] = {}

keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📅 На сегодня"), KeyboardButton(text="📅 На завтра")],
        [KeyboardButton(text="🟢 Понеділок"), KeyboardButton(text="🟢 Вівторок"), KeyboardButton(text="🟢 Середа")],
        [KeyboardButton(text="🟢 Четвер"), KeyboardButton(text="🟢 П'ятниця")],
        [KeyboardButton(text="🔗 Всі посилання на Zoom"), KeyboardButton(text="🔄 Замены")],
        [KeyboardButton(text="🔔 Нагадування"), KeyboardButton(text="🎓 Classroom")]
    ],
    resize_keyboard=True,
    is_persistent=True
)

def get_week_type(target_date: datetime):
    start_date = datetime(2026, 8, 31, tzinfo=KYIV)
    target_monday = target_date - timedelta(days=target_date.weekday())
    start_monday = start_date - timedelta(days=start_date.weekday())
    days_diff = (target_monday - start_monday).days
    week_index = days_diff // 7
    if week_index % 2 == 0:
        return "Над рискою"
    else:
        return "Під рискою"

SCHEDULE = {
    "Понеділок": [
        ("1 пара (8:30-9:50)", "Вільно", None),
        ("2 пара (10:00-11:20)", "Квітівництво — Жупіньська Катерина Юріївна", "https://us05web.zoom.us/j/9856624171?pwd=vdxkCpVL6bpNo514BbcLE7iKNWLsGK.1"),
        ("3 пара (12:00-13:20)", "Фізра — Тетяна Дрокина", "https://us04web.zoom.us/j/5318097982?pwd=aK3pQZ6y4arwePmfQlUIXpUQWPndkb.1"),
        ("4 пара (13:30-14:50)", "Над рискою: Грунтознавство — Ковалжи Наталія Ігорівна\nПід рискою: Основи права — Циганенко Роман Петрович", "https://us02web.zoom.us/j/3188320656?pwd=QWgycFc4S2JjUXk5ZDhoNnhrYjljdz09&omn=82972358550"),
        ("Класний час (11:00-11:45)", "Класний час — Тетяна Рєзнік", "https://us04web.zoom.us/j/7383992789?pwd=EsaUDEGNkThFS3cmK3R0CDeRn3sUtZ.1&omn=72038980716")
    ],
    "Вівторок": [
        ("1 пара (8:30-9:50)", "Вільно", None),
        ("2 пара (10:00-11:20)", "Вільно", None),
        ("3 пара (12:00-13:20)", "Екологія — Батіг Ганна Володимирівна", "https://us02web.zoom.us/j/8467559257?pwd=emE1NzZuS0RiV0tOODN6OTFtU0twUT09"),
        ("4 пара (13:30-14:50)", "Інформатика — Бембель Олександр Дмитрович", "https://us02web.zoom.us/j/7546161590?pwd=Yk8vNWU2bnpXSFpsTHBPZHBGOWV3dz09")
    ],
    "Середа": [
        ("1 пара (8:30-9:50)", "Вільно", None),
        ("2 пара (10:00-11:20)", "Креслення — Переходович Світлана Сергіївна", "https://us04web.zoom.us/j/74812602094?pwd=LtakeMi2lnjEbJZVqbnt2mbyXUhaxJ.1"),
        ("3 пара (12:00-13:20)", "Історія — Орел Олександр Сергійович", "https://us04web.zoom.us/j/9790221936?pwd=1234567&omn=71559763873"),
        ("4 пара (13:30-14:50)", "Основи права — Циганенко Роман Петрович", "https://us05web.zoom.us/j/7399873325?pwd=SVFFQUsrK3dpSTZ5NHlOWTJPZ2cxQT09")
    ],
    "Четвер": [
        ("1 пара (8:30-9:50)", "Вільно", None),
        ("2 пара (10:00-11:20)", "Грунтознавство — Ковалжи Наталія Ігорівна", "https://us02web.zoom.us/j/3188320656?pwd=QWgycFc4S2JjUXk5ZDhoNnhrYjljdz09&omn=82972358550"),
        ("3 пара (12:00-13:20)", "Ботаніка — Сеніна Ірина Леонідівна", "https://us04web.zoom.us/j/75480487895?pwd=REZ04jdCCFGTu8srgqa1vFOXCaaPzo.1"),
        ("4 пара (13:30-14:50)", "Інформатика — Бембель Олександр Дмитрович", "https://us02web.zoom.us/j/7546161590?pwd=Yk8vNWU2bnpXSFpsTHBPZHBGOWV3dz09")
    ],
    "П'ятниця": [
        ("1 пара (8:30-9:50)", "Ботаніка — Сеніна Ірина Леонідівна", "https://us04web.zoom.us/j/75480487895?pwd=REZ04jdCCFGTu8srgqa1vFOXCaaPzo.1"),
        ("2 пара (10:00-11:20)", "Англійська мова — Камишнікова Анна", "https://us04web.zoom.us/j/4492224328?pwd=Q21OQjBQdUxWejRMczBRczQ1c0ZSdz09"),
        ("3 пара (12:00-13:20)", "Вільно", None),
        ("4 пара (13:30-14:50)", "Вільно", None)
    ]
}

# Ключ — заметная часть названия предмета в нижнем регистре, значение — ссылка.
# Используется, чтобы подставить Zoom-ссылку к предмету, пришедшему из таблицы замен
# (там нет ссылок, только название предмета и преподаватель).
ZOOM_BY_SUBJECT = {
    "квіт": "https://us05web.zoom.us/j/9856624171?pwd=vdxkCpVL6bpNo514BbcLE7iKNWLsGK.1",  # квітництво / квітникарство
    "фізр": "https://us04web.zoom.us/j/5318097982?pwd=aK3pQZ6y4arwePmfQlUIXpUQWPndkb.1",
    "грунтознав": "https://us02web.zoom.us/j/3188320656?pwd=QWgycFc4S2JjUXk5ZDhoNnhrYjljdz09&omn=82972358550",
    "прав": "https://us05web.zoom.us/j/7399873325?pwd=SVFFQUsrK3dpSTZ5NHlOWTJPZ2cxQT09",
    "еколог": "https://us02web.zoom.us/j/8467559257?pwd=emE1NzZuS0RiV0tOODN6OTFtU0twUT09",
    "інформатик": "https://us02web.zoom.us/j/7546161590?pwd=Yk8vNWU2bnpXSFpsTHBPZHBGOWV3dz09",
    "креслен": "https://us04web.zoom.us/j/74812602094?pwd=LtakeMi2lnjEbJZVqbnt2mbyXUhaxJ.1",
    "історі": "https://us04web.zoom.us/j/9790221936?pwd=1234567&omn=71559763873",
    "ботаніка": "https://us04web.zoom.us/j/75480487895?pwd=REZ04jdCCFGTu8srgqa1vFOXCaaPzo.1",
    "англійськ": "https://us04web.zoom.us/j/4492224328?pwd=Q21OQjBQdUxWejRMczBRczQ1c0ZSdz09",
    "класний час": "https://us04web.zoom.us/j/7383992789?pwd=EsaUDEGNkThFS3cmK3R0CDeRn3sUtZ.1&omn=72038980716",
}

# Визуально одинаковые латинские и кириллические буквы: в таблицах колледжа
# иногда встречаются перемешанные («BIЛЬHA»). Приводим всё к кириллице, чтобы
# сравнение текста не ломалось из-за невидимой глазу разницы. Заодно ґ -> г.
_LOOKALIKES = str.maketrans({
    "a": "а", "b": "в", "c": "с", "e": "е", "h": "н", "i": "і",
    "k": "к", "m": "м", "o": "о", "p": "р", "t": "т", "x": "х", "y": "у",
    "ґ": "г",
})


def _norm(text: str | None) -> str:
    """Нижний регистр + латинские «двойники» -> кириллица + ґ -> г."""
    return (text or "").lower().translate(_LOOKALIKES)


def is_free_lesson(subject: str | None) -> bool:
    """Пара свободна — в любом написании: Вільно / Вільна / ВІЛЬНА / вільна."""
    return "вільн" in _norm(subject)


# Другие названия тех же предметов, как их пишет колледж в таблице замен.
ROOT_ALIASES = {
    "фізичн": "фізр",        # «Фізична культура» / «Фізичне виховання» = «Фізра»
    "іноземн": "англійськ",  # «Іноземна мова» = «Англійська мова»
    "біолог": "ботаніка",    # «Біологія» в таблиці замен = «Ботаніка» в расписании
}


def canonical_subject_name(subject: str) -> str:
    """Показывает известные варианты названия предмета под именем из расписания."""
    if "біолог" in _norm(subject):
        return "Ботаніка"
    return subject


def subject_root(subject: str | None) -> str | None:
    """Находит «корень» предмета (ключ из SUBJECT_ICONS / ZOOM_BY_SUBJECT) по
    вольному написанию. Единая точка для Zoom-ссылки, иконки и домашки."""
    low = _norm(subject)
    if not low:
        return None
    for key in SUBJECT_ICONS:
        if key in low:
            return key
    for alias, key in ROOT_ALIASES.items():
        if alias in low:
            return key
    return None


def find_zoom_for_subject(subject: str) -> str | None:
    root = subject_root(subject)
    return ZOOM_BY_SUBJECT.get(root) if root else None

# Тематическая иконка под конкретный предмет — ключи те же "корни", что и в
# ZOOM_BY_SUBJECT, чтобы не дублировать логику сопоставления.
SUBJECT_ICONS = {
    "квіт": "🌸",           # квітництво
    "фізр": "⚽",           # фізра
    "грунтознав": "🌍",      # ґрунтознавство
    "прав": "⚖️",          # основи права
    "еколог": "🌿",          # екологія
    "інформатик": "💻",      # інформатика
    "креслен": "📐",         # креслення
    "історі": "📜",          # історія
    "ботаніка": "🌱",        # ботаніка
    "англійськ": "🇬🇧",       # англійська мова
    "класний час": "🏫",      # класний час
}

def subject_icon(subject: str) -> str:
    if not subject or is_free_lesson(subject):
        return "🆓"
    root = subject_root(subject)
    return SUBJECT_ICONS.get(root, "📘") if root else "📘"


def canonical_subject_key(text: str) -> str:
    """Приводит вольное написание предмета к одному из "корневых" ключей из
    ZOOM_BY_SUBJECT (та же логика, что уже надёжно работает для Zoom-ссылок,
    и учитывает варианты написания вроде "Квітництво"/"Квітівництво")."""
    return subject_root(text) or _norm(text)


def _classroom_configured() -> bool:
    return bool(CLASSROOM_CLIENT_ID and CLASSROOM_CLIENT_SECRET and CLASSROOM_REFRESH_TOKEN)


def _classroom_service():
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials(
        token=None,
        refresh_token=CLASSROOM_REFRESH_TOKEN,
        client_id=CLASSROOM_CLIENT_ID,
        client_secret=CLASSROOM_CLIENT_SECRET,
        token_uri="https://oauth2.googleapis.com/token",
        scopes=CLASSROOM_SCOPES,
    )
    return build("classroom", "v1", credentials=creds, cache_discovery=False)


def _fetch_classroom_sync() -> list[dict]:
    """Синхронная (блокирующая) часть — идёт в отдельном потоке. Собирает
    свежие задания (coursework) по всем активным
    курсам Google Classroom, к которым привязан авторизованный аккаунт."""
    service = _classroom_service()

    courses = service.courses().list(courseStates=["ACTIVE"]).execute(num_retries=3).get("courses", [])

    items = []
    for course in courses:
        course_id = course["id"]
        course_name = course.get("name", "Без назви")

        cw_resp = service.courses().courseWork().list(
            courseId=course_id, orderBy="dueDate desc", pageSize=15
        ).execute(num_retries=3)

        # Какие задания уже сданы аккаунтом старосты (userId="me").
        # Если запрос не удался — считаем всё несданным, чтобы ничего не потерять.
        done_ids: set[str] = set()
        try:
            subs = _paged(
                lambda t: service.courses().courseWork().studentSubmissions().list(
                    courseId=course_id, courseWorkId="-", userId="me", pageSize=100, pageToken=t
                ),
                "studentSubmissions",
            )
            done_ids = {
                s["courseWorkId"] for s in subs
                if s.get("state") in ("TURNED_IN", "RETURNED")
            }
        except Exception as e:
            logging.warning("Classroom: статуси здачі курсу %s не отримано: %s", course_name, e)

        for cw in cw_resp.get("courseWork", []):
            due = cw.get("dueDate")
            due_str = f"{due['day']:02d}.{due['month']:02d}.{due['year']}" if due else None
            items.append({
                "course": course_name,
                "title": cw.get("title", ""),
                "description": (cw.get("description") or "").strip(),
                "due": due_str,
                "due_date_obj": (due["year"], due["month"], due["day"]) if due else None,
                "update_time": cw.get("updateTime"),
                "link": cw.get("alternateLink"),
                "type": "завдання",
                "done": cw.get("id") in done_ids,
            })

    logging.info("Classroom: курсів %d, завдань %d", len(courses), len(items))
    return items


_CLASSROOM_CACHE: dict = {"time": None, "items": None}
CLASSROOM_CACHE_SECONDS = 120


async def fetch_classroom() -> list[dict] | None:
    """Тянет сырые данные из Classroom (без фильтрации по срокам — это делают
    отдельно _group_classroom_actual и _filter_classroom_overdue).

    ВАЖНО: при сбое возвращает None (а не пустой список!) — чтобы бот не путал
    "не смог получить данные" с "заданий нет". Успешный ответ кэшируется на
    пару минут, чтобы подряд нажатые кнопки не дёргали Google по несколько раз."""
    if not _classroom_configured():
        return []

    now = datetime.now(timezone.utc)
    cached_at = _CLASSROOM_CACHE["time"]
    if cached_at and _CLASSROOM_CACHE["items"] is not None:
        if (now - cached_at).total_seconds() < CLASSROOM_CACHE_SECONDS:
            return _CLASSROOM_CACHE["items"]

    for attempt in (1, 2):
        try:
            items = await asyncio.to_thread(_fetch_classroom_sync)
            _CLASSROOM_CACHE["time"] = now
            _CLASSROOM_CACHE["items"] = items
            return items
        except Exception:
            logging.exception("Не вдалося отримати дані з Google Classroom (спроба %d/2)", attempt)
            if attempt == 1:
                await asyncio.sleep(2)
    return None


CLASSROOM_ERROR_TEXT = (
    "⚠️ Не вдалося зв'язатися з Google Classroom. Це не означає, що завдань немає — "
    "спробуй ще раз за хвилину."
)


def _group_classroom_actual(items: list[dict]) -> dict[str, list[dict]]:
    """Делит ещё не просроченные задания на корзины по оставшемуся сроку —
    как на твоей схеме: до 3 днів / до тижня / до місяця / пізніше, плюс
    отдельно свіжі завдання без дедлайну."""
    today = datetime.now(KYIV).date()
    recent_cutoff = datetime.now(KYIV).astimezone(timezone.utc) - timedelta(days=5)

    buckets: dict[str, list[dict]] = {"soon": [], "week": [], "month": [], "later": [], "nodate": []}

    for item in items:
        if item["due_date_obj"]:
            y, m, d = item["due_date_obj"]
            due_date = datetime(y, m, d).date()
            if due_date < today:
                continue  # просрочено — не сюда, это для отдельной кнопки
            days_left = (due_date - today).days
            if days_left <= 3:
                buckets["soon"].append(item)
            elif days_left <= 7:
                buckets["week"].append(item)
            elif days_left <= 30:
                buckets["month"].append(item)
            else:
                buckets["later"].append(item)
        else:
            ut = item.get("update_time")
            if not ut:
                continue
            try:
                updated = datetime.fromisoformat(ut.replace("Z", "+00:00"))
            except ValueError:
                continue
            if updated < recent_cutoff:
                continue  # старое завдання без дедлайна — неактуально
            buckets["nodate"].append(item)

    for key in ("soon", "week", "month", "later"):
        buckets[key].sort(key=lambda it: it["due_date_obj"])

    return buckets


def _filter_classroom_overdue(items: list[dict]) -> list[dict]:
    """Все задания с дедлайном в прошлом, свіжі прострочені — зверху."""
    today = datetime.now(KYIV).date()
    overdue = []
    for item in items:
        if not item["due_date_obj"]:
            continue
        y, m, d = item["due_date_obj"]
        due_date = datetime(y, m, d).date()
        if due_date < today:
            overdue.append(item)
    overdue.sort(key=lambda it: it["due_date_obj"], reverse=True)
    return overdue


def _strip_leading_date(text: str) -> str:
    """Убирает дату, которую препод сам пишет в начале названия/тексту
    (напр. "01.10. Видільні тканини" -> "Видільні тканини") — это дата, когда
    задали, а не дедлайн, и путает."""
    return re.sub(r"^\s*\d{1,2}\.\d{1,2}\.?\s*", "", text).strip()


def _filter_classroom_today(items: list[dict]) -> list[dict]:
    """Задания, дедлайн которых — сегодня (до 23:59 по Киеву)."""
    today = datetime.now(KYIV).date()
    result = []
    for item in items:
        if not item["due_date_obj"]:
            continue
        y, m, d = item["due_date_obj"]
        if datetime(y, m, d).date() == today:
            result.append(item)
    return result


def _format_classroom_item(item: dict) -> str:
    title = _strip_leading_date(item["title"])
    line = f"📌 **{item['course']}**\n{title}"

    if item["due_date_obj"]:
        today = datetime.now(KYIV).date()
        y, m, d = item["due_date_obj"]
        days_left = ((datetime(y, m, d).date()) - today).days
        if days_left <= 3:
            marker = "🔴"
        elif days_left <= 7:
            marker = "🟡"
        else:
            marker = "🟢"
        line += f"\n{marker} **Термін здачі: до {item['due']}**"

    if item["link"]:
        line += f"\n🔗 [Відкрити]({item['link']})"
    return line


async def _send_long_text(message: Message, text: str):
    for i in range(0, len(text), 4000):
        await message.answer(text[i:i + 4000], parse_mode="Markdown", disable_web_page_preview=True)


def _paged(make_request, key: str) -> list:
    """Забирает все страницы списка из Classroom API."""
    items, token = [], None
    while True:
        resp = make_request(token).execute(num_retries=3)
        items += resp.get(key, [])
        token = resp.get("nextPageToken")
        if not token:
            return items


def _fetch_grades_sync() -> list[dict]:
    """Все выставленные и возвращённые оценки по активным курсам.
    Ученик видит только assignedGrade (после того, как препод вернул работу)."""
    service = _classroom_service()
    courses = service.courses().list(courseStates=["ACTIVE"]).execute(num_retries=3).get("courses", [])

    grades, failed = [], 0
    for course in courses:
        cid = course["id"]
        try:
            works = {
                w["id"]: w
                for w in _paged(
                    lambda t: service.courses().courseWork().list(courseId=cid, pageSize=100, pageToken=t),
                    "courseWork",
                )
            }
            subs = _paged(
                lambda t: service.courses().courseWork().studentSubmissions().list(
                    courseId=cid, courseWorkId="-", userId="me", pageSize=100, pageToken=t
                ),
                "studentSubmissions",
            )
        except Exception as e:
            # напр. курс, где аккаунт — преподаватель, а не ученик
            failed += 1
            logging.warning("Оцінки: курс %s пропущено: %s", course.get("name"), e)
            continue

        for s in subs:
            if s.get("assignedGrade") is None:
                continue
            w = works.get(s.get("courseWorkId"), {})
            grades.append({
                "id": s["id"],
                "course": course.get("name", "Без назви"),
                "title": w.get("title", "Завдання"),
                "grade": s["assignedGrade"],
                "max": w.get("maxPoints"),
                "update_time": s.get("updateTime") or "",
                "link": s.get("alternateLink"),
            })

    if courses and failed == len(courses):
        raise RuntimeError("Classroom: не вдалося отримати оцінки ні по одному курсу")

    logging.info("Classroom: курсів %d, оцінок %d", len(courses), len(grades))
    return grades


def _grade_str(g: dict) -> str:
    text = f"{g['grade']:g}"
    if g.get("max"):
        text += f"/{g['max']:g}"
    return text


async def _send_plain(message: Message, text: str):
    # без parse_mode: назви завдань можуть містити * _ [ і ламати Markdown
    for i in range(0, len(text), 4000):
        await message.answer(text[i:i + 4000], disable_web_page_preview=True)


async def check_new_grades():
    """Раз в полчаса: если появилась новая (или изменённая) оценка — пишет
    старосте в личку. Первая проверка только запоминает текущие оценки."""
    global GRADES_SEEN
    if not _classroom_configured() or not ADMIN_IDS:
        return

    try:
        grades = await asyncio.to_thread(_fetch_grades_sync)
    except Exception:
        logging.exception("Не вдалося перевірити оцінки")
        return

    if GRADES_SEEN is None:
        GRADES_SEEN = {g["id"]: g["grade"] for g in grades}
        logging.info("Оцінки: запам'ятав %d поточних, далі пишу про нові", len(GRADES_SEEN))
        await save_bin()
        if JSONBIN_API_KEY and JSONBIN_BIN_ID:
            for admin_id in ADMIN_IDS:
                try:
                    await bot.send_message(
                        admin_id,
                        f"📊 Відстеження оцінок увімкнено. Запам'ятав {len(GRADES_SEEN)} поточних, "
                        "далі напишу, коли з'явиться нова.",
                    )
                except Exception:
                    logging.exception("Не вдалося надіслати повідомлення %s", admin_id)
        return

    new = [g for g in grades if GRADES_SEEN.get(g["id"]) != g["grade"]]
    if not new:
        return

    new.sort(key=lambda g: g["update_time"])
    blocks = []
    for g in new:
        block = f"📊 {g['course']}\n{_strip_leading_date(g['title'])} — {_grade_str(g)}"
        if g["link"]:
            block += f"\n🔗 {g['link']}"
        blocks.append(block)
    text = ("🎉 Нова оцінка!\n\n" if len(new) == 1 else f"🎉 Нових оцінок: {len(new)}\n\n") + "\n\n".join(blocks)

    delivered = False
    for admin_id in ADMIN_IDS:
        try:
            for i in range(0, len(text), 4000):
                await bot.send_message(admin_id, text[i:i + 4000], disable_web_page_preview=True)
            delivered = True
        except Exception:
            logging.exception("Не вдалося надіслати оцінку %s", admin_id)

    if delivered:  # якщо не вдалося нікому — спробуємо ще раз на наступній перевірці
        for g in new:
            GRADES_SEEN[g["id"]] = g["grade"]
        await save_bin()


def _jsonbin_headers():
    return {"X-Master-Key": JSONBIN_API_KEY, "Content-Type": "application/json"}


def _load_bin_sync() -> dict:
    resp = requests.get(f"{JSONBIN_BASE}/{JSONBIN_BIN_ID}/latest", headers=_jsonbin_headers(), timeout=15)
    resp.raise_for_status()
    return resp.json().get("record") or {}


def _save_bin_sync(data: dict) -> None:
    resp = requests.put(f"{JSONBIN_BASE}/{JSONBIN_BIN_ID}", json=data, headers=_jsonbin_headers(), timeout=15)
    resp.raise_for_status()


async def load_bin():
    """Подтягивает домашку и статистику пользователей из JSONBin при старте
    бота (после сна/редеплоя память бота пустая, а в JSONBin данные остались)."""
    global BIN_DATA, HOMEWORK, USERS, SUBSCRIBERS, GRADES_SEEN
    if not JSONBIN_API_KEY or not JSONBIN_BIN_ID:
        logging.info("JSONBin не настроен — домашка, статистика и напоминания работать не будут (см. README).")
        return
    try:
        BIN_DATA = await asyncio.to_thread(_load_bin_sync)
        HOMEWORK = BIN_DATA.setdefault("homework", {})
        USERS = BIN_DATA.setdefault("users", {})
        SUBSCRIBERS = set(BIN_DATA.setdefault("subscribers", []))
        GRADES_SEEN = BIN_DATA.get("grades_seen")  # None, если ещё не запоминали
        logging.info(
            "Дані з JSONBin завантажені: %d дат д/з, %d користувачів, %d підписок на нагадування",
            len(HOMEWORK), len(USERS), len(SUBSCRIBERS)
        )
    except Exception:
        logging.exception("Не вдалося завантажити дані з JSONBin")


async def save_bin():
    if not JSONBIN_API_KEY or not JSONBIN_BIN_ID:
        return
    BIN_DATA["homework"] = HOMEWORK
    BIN_DATA["users"] = USERS
    BIN_DATA["subscribers"] = list(SUBSCRIBERS)
    if GRADES_SEEN is not None:
        BIN_DATA["grades_seen"] = GRADES_SEEN
    try:
        await asyncio.to_thread(_save_bin_sync, BIN_DATA)
    except Exception:
        logging.exception("Не вдалося зберегти дані в JSONBin")


def track_user(user) -> None:
    """Записывает факт обращения пользователя к боту (в памяти; на диск
    сохраняется периодически по расписанию, см. main())."""
    now_iso = datetime.now(KYIV).isoformat(timespec="seconds")
    uid = str(user.id)
    name = user.full_name or (f"@{user.username}" if user.username else uid)
    entry = USERS.get(uid)
    if entry:
        entry["last_seen"] = now_iso
        entry["count"] = entry.get("count", 0) + 1
        entry["name"] = name
        entry["username"] = user.username
    else:
        USERS[uid] = {
            "name": name,
            "username": user.username,
            "first_seen": now_iso,
            "last_seen": now_iso,
            "count": 1,
        }


class UserTrackerMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: Message, data):
        if event.from_user:
            track_user(event.from_user)
        return await handler(event, data)


dp.message.middleware(UserTrackerMiddleware())


def find_homework_for(date_str: str, subject_full: str) -> str | None:
    day_hw = HOMEWORK.get(date_str)
    if not day_hw or not subject_full:
        return None
    entry = day_hw.get(canonical_subject_key(subject_full))
    return entry["text"] if entry else None

ZOOM_ALL = (
    "🔗 **Всі посилання на Zoom (А-22):**\n\n"
    "• **Квітівництво** (Жупіньська): [Посилання](https://us05web.zoom.us/j/9856624171?pwd=vdxkCpVL6bpNo514BbcLE7iKNWLsGK.1)\n"
    "• **Фізра** (Дрокина): [Посилання](https://us04web.zoom.us/j/5318097982?pwd=aK3pQZ6y4arwePmfQlUIXpUQWPndkb.1)\n"
    "• **Грунтознавство** (Ковалжи): [Посилання](https://us02web.zoom.us/j/3188320656?pwd=QWgycFc4S2JjUXk5ZDhoNnhrYjljdz09&omn=82972358550)\n"
    "• **Основи права** (Циганенко): [Посилання](https://us05web.zoom.us/j/7399873325?pwd=SVFFQUsrK3dpSTZ5NHlOWTJPZ2cxQT09)\n"
    "• **Екологія** (Батіг): [Посилання](https://us02web.zoom.us/j/8467559257?pwd=emE1NzZuS0RiV0tOODN6OTFtU0twUT09)\n"
    "• **Інформатика** (Бембель): [Посилання](https://us07web.zoom.us/j/7546161590?pwd=Yk8vNWU2bnpXSFpsTHBPZHBGOWV3dz09)\n"
    "• **Креслення** (Переходович): [Посилання](https://us04web.zoom.us/j/74812602094?pwd=LtakeMi2lnjEbJZVqbnt2mbyXUhaxJ.1)\n"
    "• **Історія** (Орел): [Посилання](https://us04web.zoom.us/j/9790221936?pwd=1234567&omn=71559763873)\n"
    "• **Ботаніка** (Сеніна): [Посилання](https://us04web.zoom.us/j/75480487895?pwd=REZ04jdCCFGTu8srgqa1vFOXCaaPzo.1)\n"
    "• **Англійська мова** (Камишнікова): [Посилання](https://us04web.zoom.us/j/4492224328?pwd=Q21OQjBQdUxWejRMczBRczQ1c0ZSdz09)\n"
    "• **Класний час** (Рєзнік): [Посилання](https://us04web.zoom.us/j/7383992789?pwd=EsaUDEGNkThFS3cmK3R0CDeRn3sUtZ.1&omn=72038980716)"
)


def _normalize_group(name: str) -> str:
    """Нормализует похожие варианты записи номера группы к одному виду."""
    text = (name or "").strip().casefold()
    # Кириллические и латинские буквы, которые часто визуально смешивают.
    text = text.translate(str.maketrans({
        "a": "а", "b": "в", "c": "с", "e": "е", "h": "н",
        "k": "к", "m": "м", "o": "о", "p": "р", "t": "т",
        "x": "х", "y": "у",
    }))
    # Убираем пробелы, дефисы и тире: "А - 22", "A–22", "А‑22" -> "а22".
    return re.sub(r"[\s\-‐‑‒–—―−]+", "", text)


def _find_announcement_date(rows: list[list[str]]):
    """Ищет дату вида 28.09.2026 в первых строках таблицы (обычно в заголовке)."""
    for row in rows[:5]:
        for cell in row:
            m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", cell)
            if m:
                day, month, year = map(int, m.groups())
                try:
                    return datetime(year, month, day)
                except ValueError:
                    continue
    return None


def _extract_group_rows(rows: list[list[str]], group_name: str) -> list[dict]:
    """Находит столбцы по заголовкам и извлекает строки группы.

    Поддерживает объединённые ячейки (группа указана только в первой строке
    блока), а также CSV с пустым или без пустого первого столбца."""
    result = []
    group_col = pair_col = subject_col = teacher_col = None
    header_row = None

    def header_key(value: str) -> str:
        return re.sub(r"[^а-яa-zё]", "", (value or "").casefold())

    group_headers = {"група", "группа"}
    pair_headers = {"пара", "номерпары", "пары"}
    subject_headers = {"освітнійкомпонент", "образовательныйкомпонент", "предмет"}
    teacher_headers = {"викладач", "преподаватель"}

    for row_index, row in enumerate(rows):
        keys = [header_key(cell) for cell in row]
        found_group = next((i for i, key in enumerate(keys) if key in group_headers), None)
        found_pair = next((i for i, key in enumerate(keys) if key in pair_headers), None)
        found_subject = next((i for i, key in enumerate(keys) if key in subject_headers), None)
        if found_group is not None and found_pair is not None and found_subject is not None:
            group_col, pair_col, subject_col = found_group, found_pair, found_subject
            teacher_col = next((i for i, key in enumerate(keys) if key in teacher_headers), None)
            header_row = row_index
            break

    if header_row is None:
        # Резерв для старого/изменённого экспорта без строки заголовков.
        # Определяем сдвиг по наличию пустого первого столбца.
        has_blank_leading_column = bool(rows and rows[0] and not rows[0][0].strip())
        offset = 1 if has_blank_leading_column else 0
        group_col, pair_col, subject_col, teacher_col = offset, offset + 1, offset + 2, offset + 4
        header_row = -1

    current_group = None
    target = _normalize_group(group_name)

    for row in rows[header_row + 1:]:
        cells = [c.strip() for c in row]
        if not any(cells) or len(cells) <= max(group_col, pair_col, subject_col):
            continue

        group_cell = cells[group_col]
        pair_cell = cells[pair_col]
        subject_cell = cells[subject_col]
        teacher_cell = cells[teacher_col] if teacher_col is not None and len(cells) > teacher_col else ""

        if group_cell:
            current_group = group_cell

        if not current_group or _normalize_group(current_group) != target or not pair_cell:
            continue

        result.append({"pair": pair_cell, "subject": subject_cell, "teacher": teacher_cell})

    return result


def _all_group_names(rows: list[list[str]]) -> list[str]:
    """Диагностика: собирает все непустые значения из первой колонки таблицы —
    чтобы увидеть, как реально записаны названия групп, если совпадение не нашлось."""
    names = []
    for row in rows:
        if not row:
            continue
        first = row[0].strip()
        if first and first not in names:
            names.append(f"{first!r} (нормализовано: {_normalize_group(first)!r})")
    return names


def _fetch_replacements_sync():
    """Синхронная (блокирующая) часть — запускается в отдельном потоке,
    чтобы не подвешивать бота во время сетевого запроса."""
    response = requests.get(SUBSTITUTIONS_CSV_URL, timeout=15)
    response.raise_for_status()
    text = response.content.decode("utf-8-sig", errors="replace")
    rows = list(csv.reader(io.StringIO(text)))

    announced_date = _find_announcement_date(rows)
    if not announced_date:
        return None, [], rows

    return announced_date, _extract_group_rows(rows, GROUP_NAME), rows


# Состояние проверки замен: когда последний раз УДАЧНО сходили в таблицу, какая
# дата объявления там сейчас и когда была последняя попытка (даже неудачная).
REPL_STATUS: dict = {"last_ok": None, "last_attempt": None, "announced": None}
_REPL_LOCK = asyncio.Lock()   # чтобы две одновременные проверки не дублировали запрос


async def _fetch_replacements_locked() -> bool:
    """Одна проверка таблицы замен. True — если в таблицу удалось сходить (даже
    если для группы замен нет), False — при сбое. Вызывать только под _REPL_LOCK."""
    now = datetime.now(KYIV)
    REPL_STATUS["last_attempt"] = now
    try:
        announced_date, group_rows, raw_rows = await asyncio.to_thread(_fetch_replacements_sync)
    except Exception:
        logging.exception("Ошибка при загрузке таблицы замен")
        return False

    REPL_STATUS["last_ok"] = now
    REPL_STATUS["announced"] = announced_date

    if not announced_date:
        logging.info("Проверка замен: дата объявления не найдена (или замен пока нет).")
        return True

    date_str = announced_date.strftime("%d.%m.%Y")

    if not group_rows:
        # Для группы замен нет — значит, и прежние данные на эту дату неактуальны
        # (колледж убрал строки или переписал объявление).
        REPLACEMENTS.pop(date_str, None)
        logging.info("Проверка замен на %s: для %s замен нет.", date_str, GROUP_NAME)
        logging.info("Диагностика — первые строки таблицы как есть: %s", raw_rows[:6])
        return True

    day_map: dict[int, tuple] = {}
    for row in group_rows:
        subject = row["subject"] or "Вільно"
        teacher = row["teacher"]
        if is_free_lesson(subject):
            full_subject, link = "Вільно", None   # единый вид, как в основном расписании
        else:
            display_subject = canonical_subject_name(subject)
            full_subject = f"{display_subject} — {teacher}" if teacher else display_subject
            link = find_zoom_for_subject(subject)

        # "3,4" -> применяем и к 3-й, и к 4-й паре
        for part in row["pair"].split(","):
            part = part.strip()
            if part.isdigit():
                day_map[int(part)] = (None, full_subject, link)

    REPLACEMENTS[date_str] = day_map
    logging.info("Замены на %s обновлены для %s: %s", date_str, GROUP_NAME, day_map)
    return True


async def fetch_replacements() -> bool:
    """Принудительная проверка (кнопка «Замены», расписание, старт бота)."""
    async with _REPL_LOCK:
        return await _fetch_replacements_locked()


async def ensure_fresh_replacements(max_age_seconds: int = 300):
    """Перед показом расписания: если данные замен старше max_age_seconds —
    сначала сходить в таблицу. Не чаще раза в минуту и не дольше 8 секунд,
    чтобы сбой таблицы не тормозил бота (тогда покажем то, что уже известно)."""
    async with _REPL_LOCK:
        now = datetime.now(KYIV)
        last_ok, last_attempt = REPL_STATUS["last_ok"], REPL_STATUS["last_attempt"]
        if last_ok and (now - last_ok).total_seconds() < max_age_seconds:
            return
        if last_attempt and (now - last_attempt).total_seconds() < 60:
            return
        try:
            await asyncio.wait_for(_fetch_replacements_locked(), timeout=8)
        except asyncio.TimeoutError:
            logging.warning("Таблица замен не ответила за 8 секунд — показываю то, что уже известно")


# Разовые изменения времени пар на конкретную дату (формат "%d.%m.%Y").
# TIME_OVERRIDES[date_str][номер пары] = новая строка времени.
# Дата прошла — запись можно спокойно удалить, на другие дни она не влияет.
TIME_OVERRIDES: dict[str, dict[int, str]] = {
    # 23.12.2026 — навчання без великої перерви
    "23.12.2026": {
        1: "1 пара (8:30-9:50)",
        2: "2 пара (10:00-11:20)",
        3: "3 пара (11:30-12:50)",
        4: "4 пара (13:00-14:20)",
    },
}


# Разовая подмена Zoom-ссылки на конкретную дату и пару.
# LINK_OVERRIDES[date_str][номер пары] = новая ссылка.
LINK_OVERRIDES: dict[str, dict[int, str]] = {
    # 25.12.2026 — англійська (практиканти), 2 пара.
    # Ідентифікатор конференції: 907 823 1721, код доступу: 5erCZt
    "25.12.2026": {
        2: "https://us05web.zoom.us/j/9078231721?pwd=STRndVlsUEpiQlFiVkpSSUtrMVYrQT09",
    },
}


def resolve_day_lessons(day_name, target_date):
    """Возвращает список (индекс пары, время, предмет, ссылка) для конкретного
    дня и даты, уже с учётом замен и чередования недель над/під рискою.
    Используется и в выводе расписания, и в напоминаниях."""
    lessons = SCHEDULE.get(day_name)
    if not lessons:
        return []

    week_type = get_week_type(target_date)
    date_str = target_date.strftime("%d.%m.%Y")
    day_replacements = REPLACEMENTS.get(date_str, {})

    day_time_overrides = TIME_OVERRIDES.get(date_str, {})
    day_link_overrides = LINK_OVERRIDES.get(date_str, {})

    resolved = []
    for index, (time_slot, subject, link) in enumerate(lessons, start=1):
        time_slot = day_time_overrides.get(index, time_slot)
        if index in day_replacements:
            _, subject, link = day_replacements[index]
        elif "Над рискою:" in subject and "Під рискою:" in subject:
            lines = subject.split("\n")
            if week_type == "Над рискою":
                subject = lines[0].replace("Над рискою: ", "")
            else:
                subject = lines[1].replace("Під рискою: ", "")
            # В расписании на оба варианта лежит ОДНА ссылка (от первого предмета),
            # поэтому ссылку берём по выбранному предмету, а не из кортежа.
            link = find_zoom_for_subject(subject) or link
        link = day_link_overrides.get(index, link)
        resolved.append((index, time_slot, subject, link))

    def _start_minutes(item):
        m = re.search(r"\((\d{1,2}):(\d{2})-", item[1])
        return int(m.group(1)) * 60 + int(m.group(2)) if m else 10**6

    resolved.sort(key=_start_minutes)  # сортировка устойчивая: порядок пар не ломается
    return resolved


def send_schedule_for_day(day_name, target_date):
    lessons = resolve_day_lessons(day_name, target_date)
    if not lessons:
        return f"📅 На **{day_name}** у групи А-22 занять немає (вихідний) 🎉"

    week_type = get_week_type(target_date)
    date_str_formatted = target_date.strftime("%d.%m.%Y")
    day_replacements = REPLACEMENTS.get(date_str_formatted, {})

    response = f"📅 **Розклад для групи А-22 — {day_name.upper()}** ({date_str_formatted})\n*(Тиждень: **{week_type}**)*:\n\n"

    for index, time_slot, subject, link in lessons:
        icon = subject_icon(subject)

        if link and not is_free_lesson(subject):
            response += f"🔹 **{time_slot}**\n   {icon} {subject}\n   🔗 [Підключитися до Zoom]({link})\n"
        else:
            response += f"🔹 **{time_slot}**\n   {icon} {subject}\n"

        hw_text = find_homework_for(date_str_formatted, subject)
        if hw_text:
            response += f"   📚 ДЗ: {hw_text}\n"
        response += "\n"

    if day_replacements:
        response += "🔄 *Діють офіційні заміни на цей день!*"
    return response

@dp.message(Command("start"))
async def cmd_start(message: Message):
    await message.answer(
        "Привіт! 👋 Це оновлений бот групи **А-22**. Обирай день або потрібну опцію на клавіатурі нижче:",
        reply_markup=keyboard,
        parse_mode="Markdown"
    )

@dp.message(F.text.in_(["🟢 Понеділок", "🟢 Вівторок", "🟢 Середа", "🟢 Четвер", "🟢 П'ятниця"]))
async def day_schedule(message: Message):
    day_map_num = {"Понеділок": 0, "Вівторок": 1, "Середа": 2, "Четвер": 3, "П'ятниця": 4}
    day_name = message.text.replace("🟢 ", "")
    await ensure_fresh_replacements()
    
    now = datetime.now(KYIV)
    current_weekday = now.weekday()
    target_weekday = day_map_num[day_name]
    
    # Всегда показываем предстоящий день недели или сегодняшний
    days_ahead = target_weekday - current_weekday
    if days_ahead < 0:
        days_ahead += 7
        
    target_date = now + timedelta(days=days_ahead)
    response = send_schedule_for_day(day_name, target_date)
    await message.answer(response, parse_mode="Markdown", disable_web_page_preview=True)

@dp.message(F.text.in_(["📅 На сегодня", "📅 На завтра", "Расписание на сегодня", "Расписание на завтра"]))
async def today_tomorrow_schedule(message: Message):
    await ensure_fresh_replacements()
    days_map = {0: "Понеділок", 1: "Вівторок", 2: "Середа", 3: "Четвер", 4: "П'ятниця", 5: "Субота", 6: "Неділя"}
    now = datetime.now(KYIV)
    target_date = now
    
    if "завтра" in message.text.lower():
        target_date = now + timedelta(days=1)
        
    weekday = target_date.weekday()
    day_name = days_map.get(weekday)
    
    if day_name in SCHEDULE:
        response = send_schedule_for_day(day_name, target_date)
    else:
        response = f"📅 Сьогодні/завтра (**{day_name}**) — вихідний день, пар немає! 🎉"
        
    await message.answer(response, parse_mode="Markdown", disable_web_page_preview=True)

@dp.message(F.text == "🔗 Всі посилання на Zoom")
async def all_zoom(message: Message):
    await message.answer(ZOOM_ALL, parse_mode="Markdown", disable_web_page_preview=True)

@dp.message(F.text == "🔔 Нагадування")
async def toggle_reminders(message: Message):
    uid = str(message.from_user.id)
    if uid in SUBSCRIBERS:
        SUBSCRIBERS.discard(uid)
        await message.answer("Нагадування вимкнено 🔕")
    else:
        SUBSCRIBERS.add(uid)
        await message.answer("Нагадування увімкнено 🔔 — писатиму за 5 хв до кожної пари (крім \"вільно\").")
    await save_bin()

@dp.message(Command("hw"))
async def add_homework(message: Message, command: CommandObject):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("Ця команда тільки для старости.")
        return

    args = (command.args or "").strip()
    parts = [p.strip() for p in args.split("|")]
    if len(parts) != 3:
        await message.answer(
            "Формат: /hw дд.мм.рррр | Предмет | текст завдання\n"
            "Приклад: /hw 29.09.2026 | Інформатика | Зробити лабу №3"
        )
        return

    date_str, subject, text = parts
    if not re.match(r"^\d{2}\.\d{2}\.\d{4}$", date_str):
        await message.answer("Дата має бути у форматі дд.мм.рррр, наприклад 29.09.2026")
        return

    key = canonical_subject_key(subject)
    HOMEWORK.setdefault(date_str, {})[key] = {"subject": subject, "text": text}
    await save_bin()

    note = "" if (JSONBIN_API_KEY and JSONBIN_BIN_ID) else (
        "\n\n⚠️ JSONBin не налаштований — це збережеться тільки до перезапуску бота."
    )
    await message.answer(f"Збережено: {date_str} — {subject}: {text}{note}")

@dp.message(F.text.in_(["📚 Домашнє завдання", "Домашка"]))
async def show_homework(message: Message):
    now = datetime.now(KYIV)
    today_str = now.strftime("%d.%m.%Y")
    tomorrow_str = (now + timedelta(days=1)).strftime("%d.%m.%Y")

    parts = []
    for label, date_str in (("на сьогодні", today_str), ("на завтра", tomorrow_str)):
        day_hw = HOMEWORK.get(date_str)
        if day_hw:
            lines = "\n".join(f"  • {info['subject']}: {info['text']}" for info in day_hw.values())
            parts.append(f"**Домашнє завдання {label} ({date_str}):**\n{lines}")

    if parts:
        await message.answer("\n\n".join(parts), parse_mode="Markdown")
    else:
        await message.answer("На найближчі дні домашніх завдань не записано 🎉")

def _classroom_not_configured_text() -> str:
    return (
        "Classroom ще не підключено — не налаштовані CLASSROOM_CLIENT_ID / "
        "CLASSROOM_CLIENT_SECRET / CLASSROOM_REFRESH_TOKEN."
    )


CLASSROOM_MENU = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="⏰ Здати сьогодні (до 23:59)", callback_data="cls_today")],
    [InlineKeyboardButton(text="🔴 Найближчі 3 дні", callback_data="cls_soon")],
    [InlineKeyboardButton(text="🟡 На тиждень", callback_data="cls_week")],
    [InlineKeyboardButton(text="📋 Всі актуальні", callback_data="cls_all")],
    [InlineKeyboardButton(text="⚠️ Прострочені", callback_data="cls_overdue")],
])


def _classroom_menu_for(user_id: int) -> InlineKeyboardMarkup:
    rows = list(CLASSROOM_MENU.inline_keyboard)
    if user_id in ADMIN_IDS:
        # токен Classroom привязан к аккаунту старосты — оценки личные, остальным не показываем
        rows.append([InlineKeyboardButton(text="📊 Мої оцінки", callback_data="cls_grades")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(F.text == "🎓 Classroom")
async def classroom_menu(message: Message):
    await message.answer("Що показати з Classroom?", reply_markup=_classroom_menu_for(message.from_user.id))


@dp.callback_query(F.data == "cls_grades")
async def classroom_grades(callback: CallbackQuery):
    await callback.answer()

    if callback.from_user.id not in ADMIN_IDS:
        await callback.message.answer("Оцінки доступні тільки старості.")
        return
    if not _classroom_configured():
        await callback.message.answer(_classroom_not_configured_text())
        return

    await callback.message.answer("⏳ Завантажую оцінки...")
    try:
        grades = await asyncio.to_thread(_fetch_grades_sync)
    except Exception:
        logging.exception("Не вдалося отримати оцінки з Google Classroom")
        await callback.message.answer(CLASSROOM_ERROR_TEXT)
        return

    if not grades:
        await callback.message.answer(
            "Виставлених оцінок поки немає. Оцінка з'являється тут після того, як викладач поверне роботу."
        )
        return

    by_course: dict[str, list[dict]] = {}
    for g in sorted(grades, key=lambda g: g["update_time"], reverse=True):
        by_course.setdefault(g["course"], []).append(g)

    lines = []
    for course, items in by_course.items():
        pcts = [g["grade"] / g["max"] * 100 for g in items if g.get("max")]
        avg = f" (середній {sum(pcts) / len(pcts):.0f}%)" if pcts else ""
        lines.append(f"📘 {course}{avg}")
        for g in items[:8]:
            lines.append(f"  • {_strip_leading_date(g['title'])} — {_grade_str(g)}")
        lines.append("")

    await _send_plain(callback.message, "\n".join(lines).strip())


@dp.callback_query(F.data.startswith("cls_"))
async def classroom_callback(callback: CallbackQuery):
    await callback.answer()

    if not _classroom_configured():
        await callback.message.answer(_classroom_not_configured_text())
        return

    await callback.message.answer("⏳ Перевіряю Classroom...")
    items = await fetch_classroom()
    if items is None:
        await callback.message.answer(CLASSROOM_ERROR_TEXT)
        return
    # Для старосты скрываем уже сданные задания (токен Classroom — его аккаунта,
    # так что статус "сдано" относится именно к нему). Остальным показываем всё.
    if callback.from_user.id in ADMIN_IDS:
        items = [it for it in items if not it.get("done")]
    buckets = _group_classroom_actual(items)
    action = callback.data

    if action == "cls_today":
        group = _filter_classroom_today(items)
        empty_text = "На сьогодні здавати нічого 🎉"
    elif action == "cls_soon":
        group, empty_text = buckets["soon"][:10], "На найближчі 3 дні завдань немає 🎉"
    elif action == "cls_week":
        group = (buckets["soon"] + buckets["week"])[:15]
        group.sort(key=lambda it: it["due_date_obj"])
        empty_text = "На найближчий тиждень завдань немає 🎉"
    elif action == "cls_all":
        group = buckets["soon"] + buckets["week"] + buckets["month"] + buckets["later"]
        group.sort(key=lambda it: it["due_date_obj"])
        group = (group + buckets["nodate"])[:25]
        empty_text = "Актуальних завдань немає 🎉"
    elif action == "cls_overdue":
        group, empty_text = _filter_classroom_overdue(items)[:15], "Прострочених завдань немає 🎉"
    else:
        return

    if not group:
        await callback.message.answer(empty_text)
        return

    await _send_long_text(callback.message, "\n\n".join(_format_classroom_item(it) for it in group))

@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("Ця команда тільки для старости.")
        return

    if not USERS:
        await message.answer("Поки що ніхто не писав боту.")
        return

    lines = [f"👥 Унікальних користувачів: {len(USERS)}", ""]
    for u in sorted(USERS.values(), key=lambda u: u["last_seen"], reverse=True):
        first = u["first_seen"][:16].replace("T", " ")
        last = u["last_seen"][:16].replace("T", " ")
        username = f" (@{u['username']})" if u.get("username") else ""
        lines.append(f"• {u['name']}{username}\n   повідомлень: {u['count']}, востаннє: {last}, вперше: {first}")

    text = "\n".join(lines)
    # Telegram режет сообщения длиннее ~4096 символов — на всякий случай рубим на части
    for i in range(0, len(text), 4000):
        await message.answer(text[i:i+4000])

@dp.message(F.text.in_(["🔄 Замены", "Замены"]))
async def replacements_info(message: Message):
    await message.answer("🔄 Перевіряю офіційні заміни на сайті...")
    ok = await fetch_replacements()

    if not ok:
        await message.answer(
            "⚠️ Не вдалося відкрити таблицю замін. Це не означає, що замін немає — "
            "спробуй ще раз за хвилину."
        )
        return

    today = datetime.now(KYIV).date()
    parts = []
    for date_str in sorted(REPLACEMENTS, key=lambda s: datetime.strptime(s, "%d.%m.%Y")):
        d = datetime.strptime(date_str, "%d.%m.%Y").date()
        day_reps = REPLACEMENTS[date_str]
        if d < today or not day_reps:
            continue
        if d == today:
            label = "на сьогодні"
        elif d == today + timedelta(days=1):
            label = "на завтра"
        else:
            label = f"на {DAY_NAMES.get(d.weekday(), '')}".strip()
        lines = "\n".join(f"  {pair} пара: {info[1]}" for pair, info in sorted(day_reps.items()))
        parts.append(f"**Заміни {label} ({date_str}):**\n{lines}")

    # Показываем, что именно сейчас на сайте — чтобы было видно, на какую дату
    # колледж выложил объявление и когда бот последний раз туда заходил.
    checked = REPL_STATUS["last_ok"]
    announced = REPL_STATUS["announced"]
    footer = f"🕒 Перевірено о {checked.strftime('%H:%M')}."
    if announced:
        footer += f" На сайті зараз оголошення на {announced.strftime('%d.%m.%Y')} ({DAY_NAMES.get(announced.weekday(), '')})."
    else:
        footer += " На сайті зараз немає оголошення з датою."

    if parts:
        text = "\n\n".join(parts) + "\n\n" + footer
    else:
        text = f"Замін для {GROUP_NAME} на найближчі дні немає — діє звичайний розклад ✅\n\n" + footer
    await message.answer(text, parse_mode="Markdown")

REMINDER_STAGES = [
    (10, "⏰ Через 10 хвилин"),
    (5, "⚠️ Через 5 хвилин"),
    (1, "🚨 УВАГА! Через хвилину"),
]

async def check_reminders():
    """Раз в минуту проверяет: не начинается ли у какой-то пары через 10, 5
    или 1 хвилину — и если да, шлёт напоминание всем подписанным. Несколько
    напоминаний подряд сложнее пропустить, чем одно."""
    if not SUBSCRIBERS:
        return

    now = datetime.now(KYIV)

    for offset, prefix in REMINDER_STAGES:
        target = now + timedelta(minutes=offset)
        day_name = DAY_NAMES.get(target.weekday())
        if day_name not in SCHEDULE:
            continue

        for index, time_slot, subject, link in resolve_day_lessons(day_name, target):
            m = re.search(r"\((\d{1,2}):(\d{2})-", time_slot)
            if not m:
                continue
            hh, mm = int(m.group(1)), int(m.group(2))
            if (hh, mm) != (target.hour, target.minute):
                continue
            if is_free_lesson(subject):
                continue

            icon = subject_icon(subject)
            label = time_slot.split("(")[0].strip()          # «1 пара» или «Класний час»
            head = f"{prefix} {label}:" if label.endswith("пара") else f"{prefix}:"
            text = f"{head}\n{icon} {subject}"
            if link:
                text += f"\n🔗 {link}"

            for uid in list(SUBSCRIBERS):
                try:
                    await bot.send_message(int(uid), text)
                except Exception:
                    logging.exception("Не вдалося надіслати нагадування %s", uid)


async def handle(request):
    return web.Response(text="Bot is running!")

async def web_server():
    app = web.Application()
    app.router.add_get("/", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

async def main():
    logging.basicConfig(level=logging.INFO)
    
    scheduler = AsyncIOScheduler(timezone="Europe/Kyiv")
    scheduler.add_job(fetch_replacements, 'interval', minutes=15)
    scheduler.add_job(save_bin, 'interval', minutes=15)
    scheduler.add_job(check_reminders, 'interval', minutes=1)
    scheduler.add_job(check_new_grades, 'interval', minutes=30)
    scheduler.start()
    
    await fetch_replacements()
    await load_bin()
    
    await web_server()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
