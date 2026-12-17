import asyncio
import html
import logging
import sys
from collections import defaultdict

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from config import BOT_TOKEN, MAX_CHANNELS, WELCOME_TEXT
from parser import HEADERS, ChannelPost, inspect_and_fetch_channel, parse_channel_input
from storage import Storage

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

BTN_ADD = "Добавить ссылку/айди ТГК"
BTN_EDIT = "Редактировать ТГК"
BTN_CHECK = "ПРОВЕРИТЬ НОВЫЕ ПОСТЫ"

MAX_DOWNLOAD_BYTES = 48 * 1024 * 1024  # 48 MB safe Bot API upload limit

router = Router()
db = Storage()
user_check_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


class BotStates(StatesGroup):
    waiting_for_channel = State()
    waiting_for_custom_name = State()
    waiting_for_rename = State()


def main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_ADD), KeyboardButton(text=BTN_EDIT)],
            [KeyboardButton(text=BTN_CHECK)],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def cancel_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Отмена", callback_data="cancel_action")]
        ]
    )


def build_edit_channels_view(user_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    channels = db.get_channels(user_id)
    if not channels:
        return (
            "Список отслеживаемых ТГК пока пуст.\n\n"
            f"Нажмите «{BTN_ADD}», чтобы добавить первый канал.",
            None,
        )

    lines = [f"<b>Ваши ТГК ({len(channels)}/{MAX_CHANNELS}):</b>\n"]
    rows: list[list[InlineKeyboardButton]] = []

    for idx, ch in enumerate(channels, start=1):
        cname = html.escape(ch["custom_name"])
        uname = html.escape(ch["username"])
        lines.append(f'{idx}. <b>"{cname}"</b> — <a href="https://t.me/{uname}">@{uname}</a>')
        rows.append(
            [
                InlineKeyboardButton(
                    text=f'Ник "{ch["custom_name"][:14]}"',
                    callback_data=f"ren:{ch['username']}",
                ),
                InlineKeyboardButton(
                    text=f'Удалить "{ch["custom_name"][:14]}"',
                    callback_data=f"del:{ch['username']}",
                ),
            ]
        )

    lines.append("\nНажмите на кнопку ниже, чтобы изменить название или удалить ненужный ТГК:")
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def download_media_bytes(
    session: aiohttp.ClientSession, url: str
) -> bytes | None:
    try:
        async with session.get(
            url, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=35)
        ) as resp:
            if resp.status != 200:
                return None
            cl = resp.content_length
            if cl and cl > MAX_DOWNLOAD_BYTES:
                return None
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.content.iter_chunked(65536):
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    return None
                chunks.append(chunk)
            return b"".join(chunks)
    except Exception as e:
        logger.warning("Failed to download media %s: %s", url, e)
        return None


def split_long_html_text(text: str, limit: int = 3900) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(remaining[:cut])
        remaining = remaining[cut:].lstrip("\n")
    if remaining:
        parts.append(remaining)
    return parts


async def send_text_safe(bot: Bot, chat_id: int, html_text: str, disable_preview: bool = False) -> None:
    for chunk in split_long_html_text(html_text):
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=chunk,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=disable_preview,
            )
        except Exception:
            plain = BeautifulSoup_strip(chunk)
            await bot.send_message(
                chat_id=chat_id,
                text=plain,
                parse_mode=None,
                disable_web_page_preview=disable_preview,
            )


def BeautifulSoup_strip(raw_html: str) -> str:
    from bs4 import BeautifulSoup

    return BeautifulSoup(raw_html, "html.parser").get_text()


async def send_channel_post(
    bot: Bot,
    session: aiohttp.ClientSession,
    chat_id: int,
    custom_name: str,
    post: ChannelPost,
    forwarding_restricted: bool,
) -> None:
    safe_name = html.escape(custom_name)
    header = f'<b>тгк "{safe_name}":</b>'

    # 1. If forwarding is closed by channel settings -> send ONLY the link
    if forwarding_restricted or post.link_only:
        await bot.send_message(
            chat_id=chat_id,
            text=f'{header} {post.url}',
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=False,
        )
        return

    try:
        # 2. Round video note (кружочек)
        if post.round_video:
            data = await download_media_bytes(session, post.round_video)
            if data:
                await bot.send_message(chat_id=chat_id, text=header, parse_mode=ParseMode.HTML)
                await bot.send_video_note(
                    chat_id=chat_id,
                    video_note=BufferedInputFile(data, filename=f"round_{post.post_id}.mp4"),
                )
                if post.text_html:
                    await send_text_safe(bot, chat_id, post.text_html)
                return

        # 3. Voice message (голосовое)
        if post.voice:
            data = await download_media_bytes(session, post.voice)
            if data:
                cap = f"{header}\n\n{post.text_html}".strip() if post.text_html else header
                if len(cap) <= 950:
                    await bot.send_voice(
                        chat_id=chat_id,
                        voice=BufferedInputFile(data, filename=f"voice_{post.post_id}.ogg"),
                        caption=cap,
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await bot.send_voice(
                        chat_id=chat_id,
                        voice=BufferedInputFile(data, filename=f"voice_{post.post_id}.ogg"),
                        caption=header,
                        parse_mode=ParseMode.HTML,
                    )
                    await send_text_safe(bot, chat_id, post.text_html)
                return

        # 4. Album or single/multiple photos & videos
        total_visual = len(post.photos) + len(post.videos)
        if total_visual > 1:
            media_group: list[InputMediaPhoto | InputMediaVideo] = []
            for idx, p_url in enumerate(post.photos[:10]):
                pdata = await download_media_bytes(session, p_url)
                if pdata:
                    media_group.append(
                        InputMediaPhoto(
                            media=BufferedInputFile(pdata, filename=f"photo_{post.post_id}_{idx}.jpg")
                        )
                    )
            for idx, v_url in enumerate(post.videos[: max(0, 10 - len(media_group))]):
                vdata = await download_media_bytes(session, v_url)
                if vdata:
                    media_group.append(
                        InputMediaVideo(
                            media=BufferedInputFile(vdata, filename=f"video_{post.post_id}_{idx}.mp4")
                        )
                    )

            if len(media_group) > 1:
                combined_cap = f"{header}\n\n{post.text_html}".strip() if post.text_html else header
                if len(combined_cap) <= 950:
                    media_group[0].caption = combined_cap
                    media_group[0].parse_mode = ParseMode.HTML
                    await bot.send_media_group(chat_id=chat_id, media=media_group)
                else:
                    media_group[0].caption = header
                    media_group[0].parse_mode = ParseMode.HTML
                    await bot.send_media_group(chat_id=chat_id, media=media_group)
                    if post.text_html:
                        await send_text_safe(bot, chat_id, post.text_html)
                return
            elif len(media_group) == 1:
                item = media_group[0]
                combined_cap = f"{header}\n\n{post.text_html}".strip() if post.text_html else header
                short_ok = len(combined_cap) <= 950
                cap_to_use = combined_cap if short_ok else header
                if isinstance(item, InputMediaPhoto):
                    await bot.send_photo(
                        chat_id=chat_id, photo=item.media, caption=cap_to_use, parse_mode=ParseMode.HTML
                    )
                else:
                    await bot.send_video(
                        chat_id=chat_id, video=item.media, caption=cap_to_use, parse_mode=ParseMode.HTML
                    )
                if not short_ok and post.text_html:
                    await send_text_safe(bot, chat_id, post.text_html)
                return

        elif len(post.photos) == 1:
            pdata = await download_media_bytes(session, post.photos[0])
            if pdata:
                combined_cap = f"{header}\n\n{post.text_html}".strip() if post.text_html else header
                if len(combined_cap) <= 950:
                    await bot.send_photo(
                        chat_id=chat_id,
                        photo=BufferedInputFile(pdata, filename=f"photo_{post.post_id}.jpg"),
                        caption=combined_cap,
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await bot.send_photo(
                        chat_id=chat_id,
                        photo=BufferedInputFile(pdata, filename=f"photo_{post.post_id}.jpg"),
                        caption=header,
                        parse_mode=ParseMode.HTML,
                    )
                    if post.text_html:
                        await send_text_safe(bot, chat_id, post.text_html)
                return

        elif len(post.videos) == 1:
            vdata = await download_media_bytes(session, post.videos[0])
            if vdata:
                combined_cap = f"{header}\n\n{post.text_html}".strip() if post.text_html else header
                if len(combined_cap) <= 950:
                    await bot.send_video(
                        chat_id=chat_id,
                        video=BufferedInputFile(vdata, filename=f"video_{post.post_id}.mp4"),
                        caption=combined_cap,
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await bot.send_video(
                        chat_id=chat_id,
                        video=BufferedInputFile(vdata, filename=f"video_{post.post_id}.mp4"),
                        caption=header,
                        parse_mode=ParseMode.HTML,
                    )
                    if post.text_html:
                        await send_text_safe(bot, chat_id, post.text_html)
                return

        # 5. Text post (or fallback link if post had large/unsupported media)
        body = post.text_html
        if post.has_unsupported_media or not body:
            body = f"{body}\n\n{post.url}".strip() if body else post.url
            await send_text_safe(bot, chat_id, f"{header}\n\n{body}", disable_preview=False)
        else:
            await send_text_safe(bot, chat_id, f"{header}\n\n{body}", disable_preview=True)

    except Exception as e:
        logger.warning("Fallback to post link for %s due to error: %s", post.url, e)
        fallback_text = f"{header}\n\n{post.url}"
        await bot.send_message(
            chat_id=chat_id,
            text=fallback_text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=False,
        )


# ==================== HANDLERS ====================


@router.message(CommandStart(), StateFilter("*"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        WELCOME_TEXT,
        reply_markup=main_menu_kb(),
    )


@router.callback_query(F.data == "cancel_action", StateFilter("*"))
async def cb_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("Отменено")
    if callback.message:
        await callback.message.edit_text("Действие отменено.")


@router.message(F.text == BTN_ADD, StateFilter("*"))
async def on_add_channel_btn(message: Message, state: FSMContext) -> None:
    await state.clear()
    channels = db.get_channels(message.from_user.id)
    if len(channels) >= MAX_CHANNELS:
        await message.answer(
            f"Вы уже добавили максимум ТГК ({MAX_CHANNELS} из {MAX_CHANNELS}).\n"
            f"Чтобы добавить новый, сначала удалите ненужный в разделе «{BTN_EDIT}».",
            reply_markup=main_menu_kb(),
        )
        return

    await state.set_state(BotStates.waiting_for_channel)
    await message.answer(
        "Отправьте ссылку на тгк / айди тгк",
        reply_markup=cancel_inline_kb(),
    )


@router.message(F.text == BTN_EDIT, StateFilter("*"))
async def on_edit_channels_btn(message: Message, state: FSMContext) -> None:
    await state.clear()
    text, kb = build_edit_channels_view(message.from_user.id)
    await message.answer(
        text,
        reply_markup=kb or main_menu_kb(),
        disable_web_page_preview=True,
    )


@router.callback_query(F.data.startswith("del:"), StateFilter("*"))
async def cb_delete_channel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    uname = callback.data.split(":", 1)[1]
    removed = db.remove_channel(callback.from_user.id, uname)
    if removed:
        await callback.answer(f'ТГК "{removed["custom_name"]}" удалён!')
    else:
        await callback.answer("Этот ТГК уже удалён")

    text, kb = build_edit_channels_view(callback.from_user.id)
    if callback.message:
        await callback.message.edit_text(
            text,
            reply_markup=kb,
            disable_web_page_preview=True,
        )


@router.callback_query(F.data.startswith("ren:"), StateFilter("*"))
async def cb_rename_channel(callback: CallbackQuery, state: FSMContext) -> None:
    uname = callback.data.split(":", 1)[1]
    ch = db.has_channel(callback.from_user.id, uname)
    if not ch:
        await callback.answer("ТГК не найден")
        return

    await state.set_state(BotStates.waiting_for_rename)
    await state.update_data(rename_username=uname)
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            f'Введите новое кастомное название для ТГК <b>"{html.escape(ch["custom_name"])}"</b> (@{html.escape(uname)}):',
            reply_markup=cancel_inline_kb(),
        )


@router.message(F.text == BTN_CHECK, StateFilter("*"))
async def on_check_new_posts_btn(
    message: Message, state: FSMContext, bot: Bot, http_session: aiohttp.ClientSession
) -> None:
    await state.clear()
    user_id = message.from_user.id
    lock = user_check_locks[user_id]

    if lock.locked():
        await message.answer("Проверка уже идёт, подождите пару секунд...")
        return

    async with lock:
        channels = db.get_channels(user_id)
        if not channels:
            await message.answer(
                f"У вас пока нет добавленных ТГК.\nНажмите «{BTN_ADD}», чтобы добавить каналы!",
                reply_markup=main_menu_kb(),
            )
            return

        for ch in channels:
            cname = ch["custom_name"]
            safe_cname = html.escape(cname)
            uname = ch["username"]
            last_id = ch.get("last_post_id")

            res = await inspect_and_fetch_channel(
                http_session, uname, last_post_id=last_id, only_verify=False
            )

            if res.status in ("closed", "not_channel"):
                await message.answer(
                    f'<b>тгк "{safe_cname}":</b> тгк закрыли :(',
                    parse_mode=ParseMode.HTML,
                )
                continue

            if res.status == "error":
                await message.answer(
                    f'<b>тгк "{safe_cname}":</b> ошибка соединения, попробуйте ещё раз чуть позже',
                    parse_mode=ParseMode.HTML,
                )
                continue

            if not res.posts:
                await message.answer(
                    f'<b>тгк "{safe_cname}":</b> новых постов нет',
                    parse_mode=ParseMode.HTML,
                )
                continue

            for post in res.posts:
                await send_channel_post(
                    bot=bot,
                    session=http_session,
                    chat_id=message.chat.id,
                    custom_name=cname,
                    post=post,
                    forwarding_restricted=res.forwarding_restricted,
                )
                db.update_last_post_id(user_id, uname, post.max_post_id)
                await asyncio.sleep(0.3)


@router.message(BotStates.waiting_for_channel, F.text)
async def process_channel_link(
    message: Message, state: FSMContext, http_session: aiohttp.ClientSession
) -> None:
    user_id = message.from_user.id
    channels = db.get_channels(user_id)
    if len(channels) >= MAX_CHANNELS:
        await state.clear()
        await message.answer(
            f"Достигнут лимит в {MAX_CHANNELS} ТГК.",
            reply_markup=main_menu_kb(),
        )
        return

    kind, uname = parse_channel_input(message.text)
    if kind == "closed":
        await state.clear()
        await message.answer("тгк закрыт, добавить не получится", reply_markup=main_menu_kb())
        return

    if kind == "invalid":
        await message.answer(
            "Не получилось распознать ссылку или айди.\n"
            "Отправьте ссылку вида <code>https://t.me/channel</code> или <code>@channel</code>:",
            reply_markup=cancel_inline_kb(),
        )
        return

    existing = db.has_channel(user_id, uname)
    if existing:
        await state.clear()
        await message.answer(
            f'Этот ТГК (@{html.escape(uname)}) уже добавлен под названием <b>"{html.escape(existing["custom_name"])}"</b>.',
            reply_markup=main_menu_kb(),
        )
        return

    wait_msg = await message.answer("Проверяю ТГК...")
    res = await inspect_and_fetch_channel(http_session, uname, only_verify=True)
    try:
        await wait_msg.delete()
    except Exception:
        pass

    if res.status == "closed":
        await state.clear()
        await message.answer("тгк закрыт, добавить не получится", reply_markup=main_menu_kb())
        return

    if res.status == "not_channel":
        await state.clear()
        await message.answer(
            "Это не открытый ТГК (похоже на личный аккаунт, бота или закрытый канал) — тгк закрыт, добавить не получится",
            reply_markup=main_menu_kb(),
        )
        return

    if res.status == "error":
        await message.answer(
            "Не удалось связаться с Telegram для проверки канала. Попробуйте отправить ссылку ещё раз:",
            reply_markup=cancel_inline_kb(),
        )
        return

    initial_last_id = (res.posts[-1].post_id - 1) if res.posts else 0
    await state.update_data(pending_username=uname, pending_last_id=initial_last_id)
    await state.set_state(BotStates.waiting_for_custom_name)

    note = ""
    if res.forwarding_restricted:
        note = (
            "\n<i>(Пересылка сообщений в этом ТГК закрыта его настройками — "
            "бот будет скидывать ссылки на новые посты).</i>\n"
        )

    await message.answer(
        f"ТГК <b>{html.escape(res.title)}</b> (@{html.escape(uname)}) открыт!{note}\n"
        "Напишите своё кастомное название для этого ТГК:",
        reply_markup=cancel_inline_kb(),
    )


@router.message(BotStates.waiting_for_custom_name, F.text)
async def process_custom_name(message: Message, state: FSMContext) -> None:
    custom_name = (message.text or "").strip()
    if not custom_name:
        await message.answer("Название не может быть пустым. Введите название:")
        return

    if len(custom_name) > 50:
        custom_name = custom_name[:50]

    data = await state.get_data()
    uname = data.get("pending_username")
    initial_last_id = data.get("pending_last_id", 0)
    await state.clear()

    if not uname:
        await message.answer("Произошла ошибка состояния, попробуйте добавить ТГК заново.", reply_markup=main_menu_kb())
        return

    user_id = message.from_user.id
    if len(db.get_channels(user_id)) >= MAX_CHANNELS:
        await message.answer(f"Достигнут лимит в {MAX_CHANNELS} ТГК.", reply_markup=main_menu_kb())
        return

    if db.has_channel(user_id, uname):
        await message.answer("Этот ТГК уже был добавлен.", reply_markup=main_menu_kb())
        return

    db.add_channel(user_id=user_id, username=uname, custom_name=custom_name, last_post_id=initial_last_id)
    total = len(db.get_channels(user_id))

    await message.answer(
        f'ТГК <b>"{html.escape(custom_name)}"</b> (@{html.escape(uname)}) добавлен! ({total}/{MAX_CHANNELS})\n\n'
        f"Нажмите «<b>{BTN_CHECK}</b>», чтобы проверять свежие посты.",
        reply_markup=main_menu_kb(),
    )


@router.message(BotStates.waiting_for_rename, F.text)
async def process_rename(message: Message, state: FSMContext) -> None:
    new_name = (message.text or "").strip()
    if not new_name:
        await message.answer("Название не может быть пустым. Введите новое название:")
        return
    if len(new_name) > 50:
        new_name = new_name[:50]

    data = await state.get_data()
    uname = data.get("rename_username")
    await state.clear()

    if uname and db.rename_channel(message.from_user.id, uname, new_name):
        await message.answer(
            f'Название для @{html.escape(uname)} изменено на <b>"{html.escape(new_name)}"</b>!',
            reply_markup=main_menu_kb(),
        )
    else:
        await message.answer("Не удалось найти этот ТГК.", reply_markup=main_menu_kb())


@router.message()
async def fallback_message(message: Message) -> None:
    await message.answer(
        "Используйте кнопки меню внизу:",
        reply_markup=main_menu_kb(),
    )


async def main() -> None:
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN не задан! Укажите BOT_TOKEN в файле .env")
        sys.exit(1)

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    connector = aiohttp.TCPConnector(limit=20)
    async with aiohttp.ClientSession(connector=connector) as http_session:
        await bot.get_me()
        logger.info("Бот успешно запущен и ждёт сообщений!")
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot, http_session=http_session)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен.")
