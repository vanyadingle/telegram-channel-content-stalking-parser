import asyncio
import html
import re
from dataclasses import dataclass, field
from bs4 import BeautifulSoup, NavigableString, Tag
import aiohttp

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

RESERVED_PATHS = {
    "addstickers",
    "addemoji",
    "addtheme",
    "addlist",
    "share",
    "proxy",
    "socks",
    "iv",
    "login",
    "setlanguage",
    "contact",
    "dl",
}

CLOSED_PATHS = {"joinchat", "c"}


@dataclass
class ChannelPost:
    post_id: int
    max_post_id: int
    url: str
    text_html: str = ""
    photos: list[str] = field(default_factory=list)
    videos: list[str] = field(default_factory=list)
    round_video: str | None = None
    voice: str | None = None
    has_unsupported_media: bool = False
    link_only: bool = False


@dataclass
class ChannelCheckResult:
    status: str  # "open", "closed", "not_channel", "error"
    username: str
    title: str = ""
    forwarding_restricted: bool = False
    posts: list[ChannelPost] = field(default_factory=list)
    error_message: str = ""


def parse_channel_input(raw: str) -> tuple[str, str]:
    """
    Returns (kind, value):
      - ("username", "durov")
      - ("closed", "")
      - ("invalid", "")
    """
    text = (raw or "").strip()
    if not text:
        return ("invalid", "")

    low = text.lower()
    if (
        "t.me/+" in low
        or "telegram.me/+" in low
        or "t.me/joinchat/" in low
        or "telegram.me/joinchat/" in low
        or "tg://join" in low
        or "t.me/c/" in low
        or "telegram.me/c/" in low
    ):
        return ("closed", "")

    # Numeric IDs (-100123456789 or pure digits) correspond to channels without public username
    if re.fullmatch(r"-?\d{6,20}", text):
        return ("closed", "")

    # Match t.me / telegram.me links (including t.me/s/chan or t.me/chan/123)
    m_url = re.match(
        r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z0-9_+-]+)(?:/.*)?$",
        text,
        re.IGNORECASE,
    )
    if m_url:
        seg = m_url.group(1)
        if seg.startswith("+") or seg.lower() in CLOSED_PATHS:
            return ("closed", "")
        if seg.lower() in RESERVED_PATHS:
            return ("invalid", "")
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", seg):
            return ("username", seg.lower())
        return ("invalid", "")

    # Match @username or bare username
    m_user = re.fullmatch(r"@?([A-Za-z][A-Za-z0-9_]{3,31})", text)
    if m_user:
        uname = m_user.group(1).lower()
        if uname in CLOSED_PATHS:
            return ("closed", "")
        if uname in RESERVED_PATHS:
            return ("invalid", "")
        return ("username", uname)

    return ("invalid", "")


def sanitize_tg_html(node: Tag | NavigableString) -> str:
    if isinstance(node, NavigableString):
        return html.escape(str(node))

    if not isinstance(node, Tag):
        return ""

    name = node.name.lower()
    if name == "br":
        return "\n"

    classes = node.get("class") or []

    # Custom emoji / web emoji wrappers -> unwrap inner emoji character
    if name == "tg-emoji" or (name == "i" and "emoji" in classes):
        return "".join(sanitize_tg_html(c) for c in node.children)

    inner = "".join(sanitize_tg_html(c) for c in node.children)

    if name in ("b", "strong"):
        return f"<b>{inner}</b>" if inner else ""
    if name in ("i", "em"):
        return f"<i>{inner}</i>" if inner else ""
    if name in ("u", "ins"):
        return f"<u>{inner}</u>" if inner else ""
    if name in ("s", "strike", "del"):
        return f"<s>{inner}</s>" if inner else ""
    if name == "code":
        return f"<code>{inner}</code>" if inner else ""
    if name == "pre":
        return f"<pre>{inner}</pre>" if inner else ""
    if name == "blockquote":
        return f"<blockquote>{inner}</blockquote>" if inner else ""
    if name == "tg-spoiler" or "tg-spoiler" in classes:
        return f"<tg-spoiler>{inner}</tg-spoiler>" if inner else ""
    if name == "a":
        href = (node.get("href") or "").strip()
        if href.startswith("/"):
            href = "https://t.me" + href
        if href.startswith(("http://", "https://", "tg://")) and inner.strip():
            safe_href = html.escape(href, quote=True)
            return f'<a href="{safe_href}">{inner}</a>'
        return inner

    return inner


def _extract_bg_url(style: str) -> str | None:
    if not style:
        return None
    m = re.search(r"background-image\s*:\s*url\(['\"]?(https?://[^'\")]+)['\"]?\)", style)
    return m.group(1) if m else None


def _parse_feed_posts(feed_html: str, username: str) -> list[ChannelPost]:
    soup = BeautifulSoup(feed_html, "html.parser")
    posts: list[ChannelPost] = []

    for msg_div in soup.select("div.tgme_widget_message"):
        classes = msg_div.get("class") or []
        if "service_message" in classes:
            continue

        data_post = msg_div.get("data-post") or ""
        if "/" not in data_post:
            continue
        ch_part, id_part = data_post.split("/", 1)
        if ch_part.lower() != username.lower() or not id_part.isdigit():
            continue

        post_id = int(id_part)
        max_post_id = post_id
        post_url = f"https://t.me/{username}/{post_id}"

        bubble = msg_div.select_one("div.tgme_widget_message_bubble")
        if not bubble:
            continue

        # Remove reply quote & link preview blocks so their thumbnails/texts aren't mixed with the post itself
        for extra in bubble.select("a.tgme_widget_message_reply, a.tgme_widget_message_link_preview"):
            extra.decompose()

        # Check grouped post IDs inside photo/video albums
        for media_a in bubble.select(
            "a.tgme_widget_message_photo_wrap, a.tgme_widget_message_video_player"
        ):
            href = media_a.get("href") or ""
            m_id = re.search(rf"t\.me/{re.escape(username)}/(\d+)", href, re.IGNORECASE)
            if m_id:
                gid = int(m_id.group(1))
                if gid > max_post_id:
                    max_post_id = gid

        # Round video note (кружочек)
        round_video: str | None = None
        rv_tag = bubble.select_one(
            "div.tgme_widget_message_roundvideo_wrap video, video.tgme_widget_message_roundvideo"
        )
        if rv_tag and rv_tag.get("src"):
            round_video = rv_tag["src"].strip()
        elif bubble.select_one("a.tgme_widget_message_roundvideo_player"):
            round_video = None

        # Voice message
        voice: str | None = None
        voice_tag = bubble.select_one("audio.tgme_widget_message_voice")
        if voice_tag:
            voice = (voice_tag.get("src") or voice_tag.get("data-ogg") or "").strip() or None

        # Photos
        photos: list[str] = []
        for pw in bubble.select("a.tgme_widget_message_photo_wrap"):
            bg = _extract_bg_url(pw.get("style") or "")
            if bg and bg not in photos:
                photos.append(bg)

        # Regular videos (excluding roundvideo)
        videos: list[str] = []
        has_unsupported_media = False
        for vp in bubble.select("a.tgme_widget_message_video_player"):
            vtag = vp.select_one("video")
            if vtag and vtag.get("src"):
                vsrc = vtag["src"].strip()
                if vsrc and vsrc not in videos:
                    videos.append(vsrc)
            else:
                has_unsupported_media = True

        if bubble.select_one("a.tgme_widget_message_roundvideo_player") and not round_video:
            has_unsupported_media = True
        if bubble.select_one("a.tgme_widget_message_voice_player") and not voice:
            has_unsupported_media = True
        if bubble.select_one("div.message_media_not_supported_wrap") and not (
            photos or videos or round_video or voice
        ):
            has_unsupported_media = True

        # Text
        text_parts: list[str] = []
        for text_div in bubble.select("div.tgme_widget_message_text.js-message_text"):
            cleaned = sanitize_tg_html(text_div).strip()
            cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
            if cleaned:
                text_parts.append(cleaned)

        # Polls
        poll_div = bubble.select_one("div.tgme_widget_message_poll")
        if poll_div:
            q_el = poll_div.select_one("div.tgme_widget_message_poll_question")
            q_txt = html.escape(q_el.get_text(" ", strip=True)) if q_el else "Опрос"
            opts = [
                f"• {html.escape(o.get_text(' ', strip=True))}"
                for o in poll_div.select("div.tgme_widget_message_poll_option_text")
            ]
            poll_block = f"<b>Опрос: {q_txt}</b>"
            if opts:
                poll_block += "\n" + "\n".join(opts)
            text_parts.append(poll_block)

        # Document attachment
        doc_title_el = bubble.select_one("div.tgme_widget_message_document_title")
        if doc_title_el:
            d_title = html.escape(doc_title_el.get_text(" ", strip=True))
            text_parts.append(f"<b>Файл:</b> {d_title}")
            has_unsupported_media = True

        # Sticker
        if bubble.select_one("div.tgme_widget_message_sticker_wrap, i.tgme_widget_message_sticker"):
            if not photos:
                st_img = bubble.select_one("i.tgme_widget_message_sticker")
                bg = _extract_bg_url(st_img.get("style") or "") if st_img else None
                if bg and bg.endswith((".webp", ".png", ".jpg")):
                    photos.append(bg)
                else:
                    has_unsupported_media = True

        full_text = "\n\n".join(text_parts).strip()

        if not (full_text or photos or videos or round_video or voice):
            has_unsupported_media = True

        posts.append(
            ChannelPost(
                post_id=post_id,
                max_post_id=max_post_id,
                url=post_url,
                text_html=full_text,
                photos=photos,
                videos=videos,
                round_video=round_video,
                voice=voice,
                has_unsupported_media=has_unsupported_media,
            )
        )

    posts.sort(key=lambda p: p.post_id)
    return posts


async def _fetch_text(session: aiohttp.ClientSession, url: str) -> str:
    async with session.get(url, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=15)) as resp:
        return await resp.text(errors="ignore")


async def _probe_embed_post(
    session: aiohttp.ClientSession, username: str, post_id: int
) -> tuple[bool, bool]:
    """
    Probes https://t.me/<username>/<post_id>?embed=1&mode=tme
    Returns (exists, forwarding_restricted).
    """
    if post_id <= 0:
        return (False, False)
    url = f"https://t.me/{username}/{post_id}?embed=1&mode=tme"
    try:
        raw = await _fetch_text(session, url)
    except Exception:
        return (False, False)

    soup = BeautifulSoup(raw, "html.parser")
    err_el = soup.select_one("div.tgme_widget_message_error")
    if err_el:
        err_text = err_el.get_text(" ", strip=True).lower()
        if "post not found" in err_text or "not found" in err_text:
            return (False, False)
        if (
            "not allowed" in err_text
            or "copy" in err_text
            or "forward" in err_text
            or "open telegram" in err_text
        ):
            return (True, True)
        return (False, False)

    if soup.select_one("div.tgme_widget_message"):
        return (True, False)
    return (False, False)


async def _probe_window_any(
    session: aiohttp.ClientSession, username: str, base_id: int, span: int = 4
) -> int | None:
    """Checks [base_id .. base_id + span - 1] in parallel; returns highest existing ID or None."""
    ids = [base_id + i for i in range(span) if base_id + i > 0]
    results = await asyncio.gather(
        *(_probe_embed_post(session, username, pid) for pid in ids)
    )
    found = [pid for pid, (exists, _) in zip(ids, results) if exists]
    return max(found) if found else None


async def _find_posts_via_embed(
    session: aiohttp.ClientSession, username: str, last_post_id: int | None
) -> list[ChannelPost]:
    """
    Fallback when a channel is open ('subscribers' present) but /s/ web feed is hidden
    (for example, due to restricted forwarding / saving content).
    Finds new post IDs and returns link-only ChannelPost items.
    """
    if last_post_id is not None and last_post_id > 0:
        new_ids: list[int] = []
        cur = last_post_id + 1
        misses = 0
        # Scan forward allowing small gaps of deleted messages (up to 5 consecutive deleted IDs)
        while misses < 5 and len(new_ids) < 30:
            batch = [cur + i for i in range(5)]
            res = await asyncio.gather(
                *(_probe_embed_post(session, username, pid) for pid in batch)
            )
            any_in_batch = False
            for pid, (exists, _) in zip(batch, res):
                if exists:
                    new_ids.append(pid)
                    misses = 0
                    any_in_batch = True
                else:
                    misses += 1
            cur += 5
            if not any_in_batch and misses >= 5:
                break

        return [
            ChannelPost(
                post_id=pid,
                max_post_id=pid,
                url=f"https://t.me/{username}/{pid}",
                link_only=True,
            )
            for pid in new_ids
        ]

    # Initial check (last_post_id is None): binary search to locate the latest post ID
    low = 0
    high = 1
    for step in (1, 10, 50, 200, 1000, 5000, 20000):
        hit = await _probe_window_any(session, username, step, span=5)
        if hit is not None:
            low = hit
            high = step * 4
        else:
            high = step + 4
            break

    while high - low > 6:
        mid = (low + high) // 2
        hit = await _probe_window_any(session, username, mid, span=4)
        if hit is not None:
            low = max(low, hit)
        else:
            high = mid

    # Fine scan [max(1, low) .. low + 10]
    scan_ids = list(range(max(1, low), low + 12))
    res = await asyncio.gather(
        *(_probe_embed_post(session, username, pid) for pid in scan_ids)
    )
    existing = [pid for pid, (exists, _) in zip(scan_ids, res) if exists]
    if not existing:
        return []
    latest_id = max(existing)
    return [
        ChannelPost(
            post_id=latest_id,
            max_post_id=latest_id,
            url=f"https://t.me/{username}/{latest_id}",
            link_only=True,
        )
    ]


async def inspect_and_fetch_channel(
    session: aiohttp.ClientSession,
    username: str,
    last_post_id: int | None = None,
    only_verify: bool = False,
) -> ChannelCheckResult:
    uname = username.lower().strip().lstrip("@")
    profile_url = f"https://t.me/{uname}"
    feed_url = f"https://t.me/s/{uname}"

    try:
        profile_html, feed_html = await asyncio.gather(
            _fetch_text(session, profile_url),
            _fetch_text(session, feed_url),
        )
    except Exception as e:
        return ChannelCheckResult(
            status="error",
            username=uname,
            error_message=str(e),
        )

    p_soup = BeautifulSoup(profile_html, "html.parser")
    extra_el = p_soup.select_one("div.tgme_page_extra")
    title_el = p_soup.select_one("div.tgme_page_title")
    action_el = p_soup.select_one("a.tgme_action_button_new")

    extra_text = extra_el.get_text(" ", strip=True).lower() if extra_el else ""
    title_text = title_el.get_text(" ", strip=True) if title_el else uname
    action_text = action_el.get_text(" ", strip=True).lower() if action_el else ""

    has_feed_info = "tgme_channel_info" in feed_html
    is_channel_profile = "subscriber" in extra_text or "подписчик" in extra_text

    if not has_feed_info and not is_channel_profile:
        # Distinguish a user/bot/group from a closed/non-existent channel at add-time if helpful
        if title_el and (
            "send message" in action_text
            or "start bot" in action_text
            or "view in telegram" in action_text
            and ("member" in extra_text or extra_text.startswith("@"))
        ):
            return ChannelCheckResult(
                status="not_channel",
                username=uname,
                title=title_text,
            )
        return ChannelCheckResult(status="closed", username=uname)

    # Channel is OPEN!
    if has_feed_info:
        posts = _parse_feed_posts(feed_html, uname)

        # If checking for new posts and more than 20 new posts came out since last_post_id, paginate back up to 2 pages
        if not only_verify and last_post_id is not None and posts:
            pages_fetched = 0
            while pages_fetched < 2 and posts[0].post_id > last_post_id + 1:
                oldest_id = posts[0].post_id
                try:
                    older_html = await _fetch_text(
                        session, f"https://t.me/s/{uname}?before={oldest_id}"
                    )
                    older_posts = _parse_feed_posts(older_html, uname)
                except Exception:
                    break
                if not older_posts or older_posts[0].post_id >= oldest_id:
                    break
                existing_ids = {p.post_id for p in posts}
                posts = [p for p in older_posts if p.post_id not in existing_ids] + posts
                posts.sort(key=lambda p: p.post_id)
                pages_fetched += 1

        # Check if forwarding is restricted on the latest post
        forwarding_restricted = False
        if posts:
            _, restricted = await _probe_embed_post(session, uname, posts[-1].post_id)
            forwarding_restricted = restricted

        if only_verify:
            return ChannelCheckResult(
                status="open",
                username=uname,
                title=title_text,
                forwarding_restricted=forwarding_restricted,
                posts=posts[-1:] if posts else [],
            )

        if last_post_id is None:
            # First check after adding: return only the 1 latest post (do not dump old history!)
            new_posts = posts[-1:] if posts else []
        else:
            new_posts = [p for p in posts if p.post_id > last_post_id]

        if forwarding_restricted:
            for p in new_posts:
                p.link_only = True

        return ChannelCheckResult(
            status="open",
            username=uname,
            title=title_text,
            forwarding_restricted=forwarding_restricted,
            posts=new_posts,
        )

    # Channel is OPEN ('subscribers' on t.me/<uname>), but /s/ feed is hidden (noforwards / content protection)
    embed_posts = await _find_posts_via_embed(session, uname, last_post_id)
    return ChannelCheckResult(
        status="open",
        username=uname,
        title=title_text,
        forwarding_restricted=True,
        posts=embed_posts,
    )
