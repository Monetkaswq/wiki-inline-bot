import asyncio
import hashlib
import html
import logging
import os
import re
from urllib.parse import quote

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import (
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
WIKI_API_URL = "https://ru.wikipedia.org/w/api.php"
WIKI_SUMMARY_URL = "https://ru.wikipedia.org/api/rest_v1/page/summary/{title}"
WIKTIONARY_API_URL = "https://ru.wiktionary.org/w/api.php"
USER_AGENT = "WikiInlineTelegramBot/1.0 (https://t.me/)"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=6)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

dp = Dispatcher()
http_session: aiohttp.ClientSession | None = None


def get_session() -> aiohttp.ClientSession:
    global http_session
    if http_session is None or http_session.closed:
        http_session = aiohttp.ClientSession(
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
        )
    return http_session


async def search_titles(session: aiohttp.ClientSession, query: str, limit: int = 5) -> list[str]:
    """Ищет заголовки статей в Википедии через opensearch, затем по заголовкам (intitle)."""
    params = {
        "action": "opensearch",
        "search": query,
        "limit": limit,
        "namespace": 0,
        "format": "json",
    }
    async with session.get(WIKI_API_URL, params=params) as resp:
        if resp.status == 200:
            data = await resp.json()
            titles = data[1] if len(data) > 1 else []
            if titles:
                return titles

    # Поиск по заголовкам статей (не по случайным упоминаниям в тексте)
    intitle_params = {
        "action": "query",
        "list": "search",
        "srsearch": f"intitle:{query}",
        "srlimit": limit,
        "format": "json",
    }
    async with session.get(WIKI_API_URL, params=intitle_params) as resp:
        if resp.status != 200:
            return []
        data = await resp.json()
        return [item["title"] for item in data.get("query", {}).get("search", [])]


def parse_wiktionary_meanings(extract: str) -> str | None:
    """Извлекает секцию 'Значение' из текста статьи Викисловаря."""
    lines = extract.splitlines()
    in_meaning = False
    meanings: list[str] = []

    stop_headers = {
        "Синонимы",
        "Антонимы",
        "Гиперонимы",
        "Гипонимы",
        "Холонимы",
        "Меронимы",
        "Родственные слова",
        "Этимология",
        "Фразеологизмы и устойчивые сочетания",
        "Перевод",
        "Библиография",
        "Примечания",
        "Семантические свойства",
    }

    for raw_line in lines:
        line = raw_line.strip()
        if line == "Значение":
            in_meaning = True
            continue
        if in_meaning:
            if line in stop_headers:
                break
            if not line:
                continue
            # Убираем заглушку отсутствующего примера
            line = re.sub(r"\s*◆\s*Отсутствует пример употребления.*", "", line).strip()
            # Убираем маркер примера, если он пустой
            line = re.sub(r"\s*◆\s*$", "", line).strip()
            if line and line != "?":
                meanings.append(line)

    if not meanings:
        return None
    if len(meanings) == 1:
        return meanings[0]
    return "\n".join(f"{idx}. {m}" for idx, m in enumerate(meanings[:5], start=1))


async def search_wiktionary(session: aiohttp.ClientSession, query: str, limit: int = 3) -> list[dict]:
    """Ищет определения слова в русском Викисловаре."""
    try:
        async with session.get(
            WIKTIONARY_API_URL,
            params={
                "action": "opensearch",
                "search": query.lower(),
                "limit": limit,
                "namespace": 0,
                "format": "json",
            },
        ) as resp:
            if resp.status != 200:
                return []
            data = await resp.json()
            titles = data[1] if len(data) > 1 else []
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return []

    if not titles:
        return []

    try:
        async with session.get(
            WIKTIONARY_API_URL,
            params={
                "action": "query",
                "titles": "|".join(titles),
                "prop": "extracts",
                "explaintext": 1,
                "exsectionformat": "plain",
                "format": "json",
            },
        ) as resp:
            if resp.status != 200:
                return []
            data = await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return []

    pages = data.get("query", {}).get("pages", {})
    results: list[dict] = []
    for pid, page in pages.items():
        if str(pid).startswith("-"):
            continue
        title = page.get("title", "")
        extract = page.get("extract", "")
        meaning = parse_wiktionary_meanings(extract)
        if meaning:
            results.append(
                {
                    "title": f"{title} (Викисловарь)",
                    "extract": meaning,
                    "url": f"https://ru.wiktionary.org/wiki/{quote(title.replace(' ', '_'), safe='')}",
                    "thumbnail": None,
                    "source": "Викисловарь",
                }
            )
    return results


async def fetch_summary(session: aiohttp.ClientSession, title: str) -> dict | None:
    """Получает краткое содержание (summary) конкретной статьи Википедии."""
    url = WIKI_SUMMARY_URL.format(title=quote(title.replace(" ", "_"), safe=""))
    try:
        async with session.get(url) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return None

    extract = data.get("extract")
    if not extract:
        return None

    return {
        "title": data.get("title", title),
        "extract": extract,
        "url": data.get("content_urls", {}).get("desktop", {}).get("page", ""),
        "thumbnail": data.get("thumbnail", {}).get("source"),
        "type": data.get("type", "standard"),
    }


async def search_wikipedia(query: str, limit: int = 5) -> list[dict]:
    """Ищет статьи в русской Википедии и значения слов в Викисловаре."""
    session = get_session()
    try:
        titles, wikt_results = await asyncio.gather(
            search_titles(session, query, limit=limit),
            search_wiktionary(session, query, limit=3),
        )
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.warning("Ошибка поиска: %s", exc)
        return []

    wiki_results: list[dict] = []
    if titles:
        summaries = await asyncio.gather(
            *(fetch_summary(session, title) for title in titles),
            return_exceptions=True,
        )
        wiki_results = [
            item for item in summaries
            if isinstance(item, dict) and item.get("extract")
        ]

    # Если в Википедии нет точного совпадения заголовка, поднимаем Викисловарь наверх
    q_lower = query.lower()
    has_exact_wiki = any(item["title"].lower() == q_lower for item in wiki_results)
    if has_exact_wiki:
        combined = wiki_results[:3] + wikt_results[:2]
    else:
        combined = wikt_results[:2] + wiki_results[:3]
    return combined[:limit]


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    bot_info = await message.bot.get_me()
    username = bot_info.username or "bot"
    await message.answer(
        f"Привет! Я inline-бот для поиска значений слов в Википедии.\n\n"
        f"Просто введите в любом чате:\n"
        f"<code>@{username} слово</code>\n\n"
        f"Например: <code>@{username} синхрофазотрон</code>",
        parse_mode="HTML",
    )


@dp.inline_query()
async def inline_wiki_search(inline_query: InlineQuery) -> None:
    query = inline_query.query.strip()

    if not query:
        await inline_query.answer(
            results=[],
            cache_time=5,
            switch_pm_text="Введите слово после @username бота",
            switch_pm_parameter="help",
        )
        return

    articles = await search_wikipedia(query, limit=5)

    if not articles:
        await inline_query.answer(
            results=[
                InlineQueryResultArticle(
                    id="not_found",
                    title=f"Ничего не найдено по запросу «{query}»",
                    description="Попробуйте написать слово иначе",
                    input_message_content=InputTextMessageContent(
                        message_text=f"В Википедии не найдено статьи по запросу «{html.escape(query)}»."
                    ),
                )
            ],
            cache_time=10,
        )
        return

    results = []
    for article in articles:
        title = article["title"]
        extract = article["extract"]
        url = article["url"]

        short_extract = extract if len(extract) <= 3500 else extract[:3500].rstrip() + "..."
        description = extract[:120].replace("\n", " ") + ("..." if len(extract) > 120 else "")

        message_text = f"<b>{html.escape(title)}</b>\n\n{html.escape(short_extract)}"
        if url:
            source_name = article.get("source", "Википедии")
            link_label = "Читать в Викисловаре" if source_name == "Викисловарь" else "Читать в Википедии"
            message_text += f'\n\n<a href="{html.escape(url)}">{link_label}</a>'

        article_id = hashlib.md5(title.encode("utf-8")).hexdigest()[:16]
        results.append(
            InlineQueryResultArticle(
                id=f"wiki_{article_id}",
                title=title,
                description=description,
                thumbnail_url=article.get("thumbnail"),
                input_message_content=InputTextMessageContent(
                    message_text=message_text,
                    parse_mode="HTML",
                    disable_web_page_preview=False,
                ),
            )
        )

    await inline_query.answer(results=results, cache_time=60)


async def start_health_server() -> web.AppRunner:
    """Запускает минимальный HTTP-сервер для healthcheck на Render."""
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="OK")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("HTTP healthcheck сервер запущен на порту %s", port)
    return runner


async def start_self_ping() -> asyncio.Task | None:
    """Раз в 10 минут пингует внешний URL Render, чтобы снизить риск засыпания."""
    external_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    if not external_url:
        return None

    async def _ping_loop() -> None:
        health_url = f"{external_url}/health"
        session = get_session()
        while True:
            await asyncio.sleep(600)
            try:
                async with session.get(health_url) as resp:
                    logger.info("Self-ping %s -> %s", health_url, resp.status)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                logger.warning("Ошибка self-ping: %s", exc)

    logger.info("Включён self-ping для %s", external_url)
    return asyncio.create_task(_ping_loop())


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN. Укажите его в файле .env")

    runner = await start_health_server()
    ping_task = await start_self_ping()
    bot = Bot(token=BOT_TOKEN)
    try:
        me = await bot.get_me()
        logger.info("Бот @%s запущен (inline=%s)", me.username, me.supports_inline_queries)
        if not me.supports_inline_queries:
            logger.warning(
                "ВНИМАНИЕ: у бота выключен Inline Mode! Включите его в @BotFather командой /setinline."
            )
        await dp.start_polling(bot)
    finally:
        if ping_task:
            ping_task.cancel()
        await runner.cleanup()
        if http_session and not http_session.closed:
            await http_session.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
