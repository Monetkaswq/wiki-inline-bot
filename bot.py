import asyncio
import hashlib
import html
import logging
import os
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
    """Ищет заголовки статей через opensearch, а при пустом результате — через полнотекстовый поиск."""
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

    # Фолбэк на полнотекстовый поиск (помогает при опечатках и неточных запросах)
    fallback_params = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "srlimit": limit,
        "format": "json",
    }
    async with session.get(WIKI_API_URL, params=fallback_params) as resp:
        if resp.status != 200:
            return []
        data = await resp.json()
        return [item["title"] for item in data.get("query", {}).get("search", [])]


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
    """Ищет статьи в русской Википедии и возвращает их краткие описания."""
    session = get_session()
    try:
        titles = await search_titles(session, query, limit=limit)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.warning("Ошибка поиска в Википедии: %s", exc)
        return []

    if not titles:
        return []

    summaries = await asyncio.gather(
        *(fetch_summary(session, title) for title in titles),
        return_exceptions=True,
    )

    return [
        item for item in summaries
        if isinstance(item, dict) and item.get("extract")
    ]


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
            message_text += f'\n\n<a href="{html.escape(url)}">Читать в Википедии</a>'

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


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN. Укажите его в файле .env")

    runner = await start_health_server()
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
        await runner.cleanup()
        if http_session and not http_session.closed:
            await http_session.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
