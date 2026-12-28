"""Telegram access shared by fetch_inbox.py (CLI) and server.py (web app).

Everything here is read-only except send_text(), which only the web app's composer calls
(when sending_enabled is on). Nothing edits, deletes, reacts or marks anything as read, and
the Inbox Manager agent has no tool that reaches send_text().
"""
from __future__ import annotations

import dataclasses
import gzip
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import time
import tomllib
from telethon import TelegramClient, types, utils
from telethon.sessions import SQLiteSession, StringSession
from telethon.extensions import markdown as tmd
from telethon.helpers import add_surrogate, del_surrogate
from telethon.tl.functions.account import UpdateProfileRequest
from telethon.tl.functions.messages import (GetDialogFiltersRequest, GetForumTopicsRequest,
                                            GetUnreadMentionsRequest, MarkDialogUnreadRequest,
                                            ReadDiscussionRequest, SendReactionRequest)
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.messages import GetAvailableReactionsRequest, GetFullChatRequest, GetTopReactionsRequest

import triage

HOME = Path(os.environ.get("TG_INBOX_HOME", "~/.config/telegram-inbox")).expanduser()
CACHE = Path(os.environ.get("TG_INBOX_CACHE", "~/.cache/telegram-inbox")).expanduser()
LOGIN_HINT = f"uv run --script \"{Path(__file__).with_name('login.py')}\""


class NotLoggedIn(RuntimeError):
    pass


def load_config() -> triage.Config:
    path = HOME / "config.toml"
    data = tomllib.loads(path.read_text("utf-8")) if path.exists() else {}
    return triage.Config.from_dict(data)


def make_client(in_memory: bool = False) -> TelegramClient:
    """in_memory=True copies the login into RAM so a long-running server doesn't
    hold the session file open (the CLI can still run alongside it)."""
    creds_file, session_file = HOME / "credentials.json", HOME / "inbox.session"
    if not creds_file.exists() or not session_file.exists():
        raise NotLoggedIn(f"Not logged in. Run in a terminal:\n  {LOGIN_HINT}")
    creds = json.loads(creds_file.read_text())
    if in_memory:
        disk = SQLiteSession(str(HOME / "inbox"))
        session = StringSession(StringSession.save(disk))
        disk.close()
    else:
        session = str(HOME / "inbox")
    return TelegramClient(session, int(creds["api_id"]), creds["api_hash"], flood_sleep_threshold=60)


async def connect(client: TelegramClient):
    await client.connect()
    if not await client.is_user_authorized():
        raise NotLoggedIn(f"Telegram session expired or was revoked. Run again:\n  {LOGIN_HINT}")
    return await client.get_me()


# ---------------------------------------------------------------- formatting

def uname(entity) -> str | None:
    if getattr(entity, "username", None):
        return entity.username
    for u in getattr(entity, "usernames", None) or []:
        if getattr(u, "active", True):
            return u.username
    return None


def chat_link(entity) -> str | None:
    u = uname(entity)
    if u:
        return f"https://t.me/{u}"
    if isinstance(entity, types.User):
        return f"tg://user?id={entity.id}"
    return None


def msg_link(entity, msg_id: int) -> str | None:
    """Only supergroups and channels have per-message links."""
    if not isinstance(entity, types.Channel):
        return None
    u = uname(entity)
    return f"https://t.me/{u}/{msg_id}" if u else f"https://t.me/c/{entity.id}/{msg_id}"


def chat_kind(d) -> str:
    e = d.entity
    if isinstance(e, types.User):
        return "bot" if e.bot else "dm"
    if d.is_group:
        return "group"
    return "channel" if d.is_channel else "group"


def is_muted(d, now: datetime) -> bool:
    ns = getattr(d.dialog, "notify_settings", None)
    until = getattr(ns, "mute_until", None)
    return bool(until and until > now)


def media_kind(m) -> str | None:
    if m.poll:
        q = m.poll.poll.question
        return f"poll: {getattr(q, 'text', q)}"
    for attr, label in (("voice", "voice"), ("video_note", "video note"), ("sticker", "sticker"),
                        ("gif", "gif"), ("photo", "photo"), ("video", "video"),
                        ("audio", "audio"), ("contact", "contact"), ("geo", "location")):
        if getattr(m, attr, None):
            return label
    if m.document:
        name = getattr(m.file, "name", None)
        return f"file: {name}" if name else "file"
    return None


# Every user/chat seen in a response, by marked peer id, so avatars can be downloaded later.
ENTITIES: dict[int, object] = {}


def photo_id(entity) -> int | None:
    """Id of the current profile photo, or None when there is none (or it is hidden)."""
    return getattr(getattr(entity, "photo", None), "photo_id", None)


def remember(entity) -> int:
    peer = utils.get_peer_id(entity)
    ENTITIES[peer] = entity
    return peer


def sender_info(m, chat_entity) -> dict:
    s = m.sender
    if s is None:  # anonymous admin or channel post: show the chat itself
        return {"id": None, "peer": remember(chat_entity), "photo": photo_id(chat_entity),
                "name": m.post_author or utils.get_display_name(chat_entity), "username": None, "bot": False}
    return {"id": s.id, "peer": remember(s), "photo": photo_id(s),
            "name": utils.get_display_name(s) or "?", "username": uname(s),
            "bot": bool(getattr(s, "bot", False))}


async def download_avatar(client, entity, out_dir: Path, big: bool = False) -> Path | None:
    """Profile photo, cached on disk per photo id: small (160px) for lists, big (640px) for the profile card."""
    pid = photo_id(entity)
    if not pid:
        return None
    path = out_dir / f"{utils.get_peer_id(entity)}_{pid}{'_big' if big else ''}.jpg"
    if not path.exists():
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        data = await client.download_profile_photo(entity, file=bytes, download_big=big)
        if not data:
            return None
        path.write_bytes(data)
    return path


MAX_IMAGE_BYTES = 8_000_000


def image_info(m) -> dict | None:
    """What the web app can show inline: photos, image files, static stickers, video/GIF posters."""
    f = m.file
    if not f:
        return None
    dims = {"w": f.width or None, "h": f.height or None}
    if m.photo:
        return {"kind": "photo", **dims}
    doc = m.document
    if not doc:
        return None
    mime = f.mime_type or ""
    if m.sticker:
        kind = {"image/webp": "sticker", "application/x-tgsticker": "lottie", "video/webm": "vsticker"}.get(mime)
        return {"kind": kind, **dims} if kind else None
    if m.gif or m.video or m.video_note:
        return {"kind": "video", **dims} if getattr(doc, "thumbs", None) else None
    if mime.startswith("image/") and mime != "image/svg+xml" and (f.size or 0) <= MAX_IMAGE_BYTES:
        return {"kind": "image", **dims}
    return None


async def download_image(client, chat: "Chat", msg_id: int, out_dir: Path) -> tuple[Path, str] | None:
    """Fetch the picture of one message (or a video's poster frame), cached on disk."""
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for cached in out_dir.glob(f"{chat.id}_{msg_id}.*"):
        return cached, MIME_BY_EXT.get(cached.suffix, "application/octet-stream")
    m = await client.get_messages(chat.entity, ids=msg_id)
    info = image_info(m) if m else None
    if not info:
        return None
    if info["kind"] == "video":
        data, mime = await client.download_media(m, file=bytes, thumb=-1), "image/jpeg"
    elif info["kind"] == "lottie":  # animated sticker: gzipped Lottie JSON, served unzipped
        data, mime = gzip.decompress(await client.download_media(m, file=bytes) or b"") or None, "application/json"
    else:
        data, mime = await client.download_media(m, file=bytes), m.file.mime_type or "image/jpeg"
    if not data:
        return None
    ext = {v: k for k, v in MIME_BY_EXT.items()}.get(mime, ".bin")
    path = out_dir / f"{chat.id}_{msg_id}{ext}"
    path.write_bytes(data)
    return path, mime


def file_info(m) -> dict | None:
    """A document the page can't show inline (xlsx, pdf, zip, audio...): name + size for a download card."""
    doc = m.document
    if not doc or m.sticker or m.gif or m.video or m.video_note or image_info(m):
        return None
    f = m.file
    name = getattr(f, "name", None) or f"file{getattr(f, 'ext', '') or ''}"
    return {"name": name, "size": f.size or 0, "mime": f.mime_type or "application/octet-stream"}


MAX_FILE_BYTES = 200_000_000


def safe_filename(name: str) -> str:
    name = Path(name.replace("\\", "/")).name.strip().lstrip(".") or "file"
    return "".join(ch for ch in name if ch >= " " and ch not in '<>:"/|?*')[:180] or "file"


async def download_file(client, chat: "Chat", msg_id: int, out_dir: Path) -> tuple[Path, dict] | None:
    """Fetch the document of one message to disk (cached), for the download card."""
    folder = out_dir / f"{chat.id}_{msg_id}"
    m = await client.get_messages(chat.entity, ids=msg_id)
    info = file_info(m) if m else None
    if not info or info["size"] > MAX_FILE_BYTES:
        return None
    path = folder / safe_filename(info["name"])
    if not (path.exists() and path.stat().st_size == info["size"]):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(path.name + ".part")
        got = await client.download_media(m, file=str(tmp))
        if not got:
            return None
        os.replace(got, path)
    return path, info


MIME_BY_EXT = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif",
               ".json": "application/json", ".webm": "video/webm",
               ".heic": "image/heic", ".bmp": "image/bmp"}


def to_dict(m, entity, tz, text_chars: int, mine_reply_ids: set[int] | frozenset = frozenset()) -> dict:
    text = m.message or ""
    if text_chars and len(text) > text_chars:
        text = text[:text_chars] + "…"
    return {
        "id": m.id,
        "chat_id": utils.get_peer_id(entity),
        "topic_id": topic_of(m) if getattr(entity, "forum", False) else None,
        "image": image_info(m),
        "file": file_info(m),
        "date": m.date.astimezone(tz).strftime("%Y-%m-%d %H:%M"),
        "ts": m.date.timestamp(),  # exact time (seconds), for thread rules
        "sender": sender_info(m, entity),
        "text": text,
        "out": bool(m.out),
        "mentioned": bool(m.mentioned),
        "reply_to_me": m.id in mine_reply_ids,
        "reply_to": reply_target(m),
        "thread_top": thread_top(m),
        "reply_count": reply_count(m),
        "media": media_kind(m),
        "forwarded": bool(m.fwd_from),
        "fwd": fwd_info(m, tz),
        "link": msg_link(entity, m.id),
        "pinned": bool(getattr(m, "pinned", False)),
        "edited": bool(getattr(m, "edit_date", None)) and not getattr(m, "edit_hide", False),
        "ments": text_mentions(m),
        "links": text_links(m),
        "codes": text_codes(m),
        "src": ComposerMarkdown.unparse(m.message, m.entities) if m.out and m.entities else None,
        "reactions": [{"emoji": getattr(r.reaction, "emoticon", None) or "★", "count": r.count,
                       "mine": r.chosen_order is not None}
                      for r in (getattr(getattr(m, "reactions", None), "results", None) or [])],
    }


def fwd_info(m, tz) -> dict | None:
    """Who a forwarded message originally came from, like Telegram's "Forwarded from X"."""
    f = m.fwd_from
    if not f:
        return None
    who, peer, photo = f.from_name, None, None  # from_name: someone who hides their account
    fw = getattr(m, "forward", None)
    ent = (getattr(fw, "sender", None) or getattr(fw, "chat", None)) if fw else None
    if ent is not None:
        who, peer, photo = utils.get_display_name(ent) or who, utils.get_peer_id(ent), photo_id(ent)
    elif f.from_id is not None:
        peer = utils.get_peer_id(f.from_id)
    if not who and f.saved_from_peer is None and peer is None:
        who = "a hidden account"
    return {"name": who or "someone", "peer": peer, "photo": photo,
            "date": f.date.astimezone(tz).strftime("%Y-%m-%d %H:%M") if f.date else None,
            "post": f.channel_post}


def text_mentions(m) -> list[list[int]]:
    """Tags of people by name (no @username): [offset, length, user_id] in UTF-16 units, like JS strings."""
    return [[e.offset, e.length, e.user_id] for e in (m.entities or [])
            if isinstance(e, (types.MessageEntityMentionName, types.InputMessageEntityMentionName)) and hasattr(e, "user_id")]


def text_links(m) -> list[list]:
    """Links Telegram marked in the text: [offset, length, url] in UTF-16 units, like JS strings.
    url is the hidden target of a text link ("details here"), or None for a visible link
    (the text itself is the link, e.g. "t.me/x" or "docs.google.com/..." without https://)."""
    out = []
    for e in m.entities or []:
        if isinstance(e, types.MessageEntityTextUrl):
            out.append([e.offset, e.length, e.url])
        elif isinstance(e, types.MessageEntityUrl):
            out.append([e.offset, e.length, None])
    return out


def text_codes(m) -> list[list]:
    """Code in the text: [offset, length, language] in UTF-16 units, like JS strings.
    language is None for `inline code`, and "" or a name ("sql") for a ```block```."""
    out = []
    for e in m.entities or []:
        if isinstance(e, types.MessageEntityCode):
            out.append([e.offset, e.length, None])
        elif isinstance(e, types.MessageEntityPre):
            out.append([e.offset, e.length, e.language or ""])
    return out


def _person(u) -> dict:
    return {"id": u.id, "peer": u.id, "name": utils.get_display_name(u) or "Deleted account",
            "username": getattr(u, "username", None), "photo": photo_id(u), "bot": bool(getattr(u, "bot", False))}


async def members(client, chat: Chat, q: str = "", limit: int = 12, recent: list | None = None) -> list[dict]:
    """People you can @-tag in a chat: those who spoke recently first (like Slack), then everyone else
    who matches. Uses Telegram's member search, so it works in big groups too."""
    if chat.kind == "dm":
        return [_person(chat.entity)] if isinstance(chat.entity, types.User) else []
    me = await client.get_me(input_peer=True)
    seen, out = {getattr(me, "user_id", None)}, []
    def add(u):
        if isinstance(u, types.User) and u.id not in seen and not u.deleted:
            seen.add(u.id)
            out.append(_person(u))
    fq = _fold(q)
    for u in recent or []:
        if not fq or fq in _fold(utils.get_display_name(u)) or fq in _fold(u.username or ""):
            add(u)
    if len(out) < limit and not (isinstance(chat.entity, types.Channel) and chat.entity.broadcast):
        try:
            for u in await client.get_participants(chat.entity, search=q, limit=limit * 2):
                add(u)
        except Exception:  # noqa: BLE001 - member list hidden by the admins: recent speakers only
            pass
    return out[:limit]


def _fold(s: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFD", s or "").replace("đ", "d").replace("Đ", "D")
    return "".join(c for c in s if unicodedata.category(c) != "Mn").lower()


async def recent_speakers(client, chat: Chat, limit: int = 200) -> list:
    """People who wrote in the chat lately, most recent first."""
    out, seen = [], set()
    async for m in client.iter_messages(chat.entity, limit=limit):
        s = m.sender
        if isinstance(s, types.User) and s.id not in seen:
            seen.add(s.id)
            out.append(s)
    return out


async def ensure_mentionable(client, chat: Chat, text: str) -> None:
    """[Name](tg://user?id=N) tags need Telegram to know N (its access hash); look the person up in
    the chat by name if needed, otherwise Telethon would silently send plain text instead of a tag."""
    import re
    for name, uid in re.findall(r"\[([^\]]+)\]\(tg://user\?id=(\d+)\)", text):
        try:
            await client.get_input_entity(int(uid))
            continue
        except Exception:  # noqa: BLE001 - not cached yet
            pass
        try:
            await client.get_participants(chat.entity, search=name[:64], limit=20)
        except Exception:  # noqa: BLE001 - members hidden: it goes out as plain text
            pass


GENERAL_TOPIC = 1  # a forum group's "General" topic; its messages carry no topic header


def topic_of(m) -> int:
    """The forum topic a message belongs to (Telegram Topics, shown as Slack channels)."""
    r = m.reply_to
    if isinstance(r, types.MessageReplyHeader) and r.forum_topic:
        return r.reply_to_top_id or r.reply_to_msg_id
    return GENERAL_TOPIC


def reply_target(m) -> int | None:
    r = m.reply_to
    if not isinstance(r, types.MessageReplyHeader) or not r.reply_to_msg_id:
        return None
    if r.reply_to_peer_id:          # reply to a message in another chat
        return None
    if r.forum_topic and not r.reply_to_top_id:  # just posted inside a topic, not a reply
        return None
    return r.reply_to_msg_id


def thread_top(m) -> int | None:
    """Telegram's own thread root for a reply in a supergroup (reply_to_top_id), else the message
    it replies to. In forum topics the top is the topic, so the app follows reply_to instead."""
    r = m.reply_to
    if not isinstance(r, types.MessageReplyHeader) or not r.reply_to_msg_id or r.reply_to_peer_id:
        return None
    if r.forum_topic:
        return reply_target(m)
    return r.reply_to_top_id or r.reply_to_msg_id


def reply_count(m) -> int:
    """How many replies Telegram counts under this message (supergroups), 0 if unknown."""
    rp = getattr(m, "replies", None)
    return int(rp.replies or 0) if rp and not rp.comments else 0


async def thread(client, cfg: triage.Config, chat: Chat, msg_id: int, topic: int | None = None) -> dict:
    """A Slack-style thread for any message in it: climb the reply chain to the root, then collect
    every reply under it (Telegram's own thread in supergroups, else by following reply chains)."""
    tz = ZoneInfo(cfg.timezone)
    e = chat.entity
    m = await client.get_messages(e, ids=msg_id)
    if not m:
        raise LookupError("message not found")
    root, seen = m, {m.id}
    while True:
        r = root.reply_to
        if not isinstance(r, types.MessageReplyHeader) or not r.reply_to_msg_id or r.reply_to_peer_id:
            break
        if r.forum_topic and not r.reply_to_top_id:
            break  # a post in a topic, not a reply
        up = r.reply_to_msg_id if r.forum_topic else (r.reply_to_top_id or r.reply_to_msg_id)
        if chat.forum and up == topic_of(root):
            break
        if up in seen or len(seen) > 40:
            break
        seen.add(up)
        p = await client.get_messages(e, ids=up)
        if not p or isinstance(p, types.MessageService):
            break
        root = p
    replies = None
    megagroup = isinstance(e, types.Channel) and e.megagroup and not chat.forum
    if megagroup:
        try:
            replies = [x async for x in client.iter_messages(e, reply_to=root.id, limit=300)]
        except Exception:  # noqa: BLE001 - fall back to following reply chains
            replies = None
    complete = replies is not None
    if replies is None:
        scope = {}
        if chat.forum and topic_of(root) != GENERAL_TOPIC:
            scope = {"reply_to": topic_of(root)}
        later = [x async for x in client.iter_messages(e, limit=1500, min_id=root.id, **scope)]
        ids, replies = {root.id}, []
        for x in sorted(later, key=lambda x: x.id):
            if reply_target(x) in ids:
                ids.add(x.id)
                replies.append(x)
    replies = sorted((x for x in replies if not isinstance(x, types.MessageService)), key=lambda x: x.id)
    mine = set(await my_reply_targets(client, e, replies))
    return {"root": to_dict(root, e, tz, 4000), "replies": [to_dict(x, e, tz, 4000, mine) for x in replies],
            "complete": complete}


async def my_reply_targets(client, entity, msgs) -> dict[int, object]:
    """{incoming message id: my message it replies to}"""
    wanted = {m.id: reply_target(m) for m in msgs if not m.out}
    targets = sorted({t for t in wanted.values() if t})
    mine: dict[int, object] = {}
    for i in range(0, len(targets), 100):
        got = await client.get_messages(entity, ids=targets[i:i + 100])
        mine |= {t.id: t for t in got if t is not None and t.out}
    return {mid: mine[t] for mid, t in wanted.items() if t in mine}


# ---------------------------------------------------------------- dialogs

@dataclass
class Chat:
    """One dialog, kept in memory so tools can resolve chats by name or id."""
    id: int
    name: str
    username: str | None
    kind: str
    muted: bool
    archived: bool
    pinned: bool
    date: datetime | None
    entity: object
    dialog: object
    forum: bool = False

    def info(self) -> dict:
        d = self.dialog
        return {
            "id": self.id, "name": self.name, "username": self.username, "kind": self.kind,
            "muted": self.muted, "archived": self.archived, "pinned": self.pinned,
            "unread_count": d.unread_count, "unread_mentions": d.unread_mentions_count,
            "unread_mark": bool(getattr(d.dialog, "unread_mark", False)),
            "link": chat_link(self.entity), "photo": photo_id(self.entity), "forum": self.forum,
            "last_ts": self.date.timestamp() if self.date else 0,
        }


async def load_chats(client, include_archived: bool) -> list[Chat]:
    now = datetime.now(timezone.utc)
    chats = []
    async for d in client.iter_dialogs(archived=None if include_archived else False):
        e = d.entity
        is_self = isinstance(e, types.User) and e.is_self
        remember(e)
        chats.append(Chat(id=d.id, name="Saved Messages" if is_self else (d.name or "?"),
                          username=uname(e), kind=chat_kind(d),
                          muted=is_muted(d, now), archived=bool(d.archived), pinned=bool(d.pinned),
                          date=d.date, entity=e, dialog=d, forum=bool(getattr(e, "forum", False))))
    return chats


def find_chats(chats: list[Chat], query: str | int) -> list[Chat]:
    q = str(query).strip()
    exact = [c for c in chats if str(c.id) == q or (c.username and q.lstrip("@").casefold() == c.username.casefold())]
    if exact:
        return exact
    return [c for c in chats if triage.match_any([q], title=c.name)]


# ---------------------------------------------------------------- snapshot

async def read_chat_window(client, d, scan: int, cutoff: datetime | None) -> list:
    msgs = []
    if cutoff:
        async for m in client.iter_messages(d.entity, limit=scan):
            if m.date < cutoff:
                break
            msgs.append(m)
    else:
        read_upto = getattr(d.dialog, "read_inbox_max_id", 0) or 0
        msgs = [m async for m in client.iter_messages(d.entity, limit=scan, min_id=read_upto)]

    # Mentions can sit far back in a busy group; fetch them directly so none are missed.
    if d.unread_mentions_count:
        res = await client(GetUnreadMentionsRequest(
            peer=d.input_entity, offset_id=0, add_offset=0,
            limit=min(d.unread_mentions_count, 50), max_id=0, min_id=0))
        have = {m.id for m in msgs}
        missing = [m.id for m in res.messages if m.id not in have]
        if missing:
            msgs += [m for m in await client.get_messages(d.entity, ids=missing) if m]
    return [m for m in msgs if not isinstance(m, types.MessageService)]


async def snapshot(client, me, cfg: triage.Config, chats: list[Chat], *, hours: float | None = None,
                   chat_filter: str | None = None, scan_override: int | None = None,
                   max_chats: int = 150) -> dict:
    tz = ZoneInfo(cfg.timezone)
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=hours) if hours else None
    if chat_filter:  # deep dive: keep everything that was scanned
        cfg = dataclasses.replace(cfg)
        cfg.limit_must = cfg.limit_maybe = cfg.limit_noise = scan_override or max(cfg.scan, cfg.limit_must)

    picked = find_chats(chats, chat_filter) if chat_filter else chats
    entries = []
    for c in picked:
        d = c.dialog
        info = c.info()
        if cutoff:
            if not c.date or c.date < cutoff:
                continue
        elif not (d.unread_count or d.unread_mentions_count or info["unread_mark"] or chat_filter):
            continue

        if chat_filter:
            scan = scan_override or max(cfg.scan, cfg.limit_must)
        elif c.kind in ("channel", "bot") or c.archived:
            scan = cfg.limit_noise
        elif c.muted and cfg.treat_muted_as_noise:
            scan = cfg.scan_noise
        else:
            scan = cfg.scan
        raw = await read_chat_window(client, d, scan, cutoff)
        if chat_filter and not cutoff and not raw:  # nothing unread: show recent history instead
            raw = [m async for m in client.iter_messages(c.entity, limit=cfg.limit_must)
                   if not isinstance(m, types.MessageService)]
        mine = set(await my_reply_targets(client, c.entity, raw))
        entry = triage.process_chat(info, [to_dict(m, c.entity, tz, cfg.text_chars, mine) for m in raw], cfg)
        read_upto = getattr(d.dialog, "read_inbox_max_id", 0) or 0
        if entry["tier"] == triage.MUST and not cutoff and read_upto and cfg.context_before:
            ctx = await client.get_messages(c.entity, limit=cfg.context_before, offset_id=read_upto + 1)
            entry["context_before"] = [to_dict(m, c.entity, tz, cfg.text_chars) for m in reversed(ctx)
                                       if not isinstance(m, types.MessageService)]
        entries.append(entry)
        if len(entries) >= max_chats:
            break

    meta = {
        "generated_at": now.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z"),
        "mode": f"chat '{chat_filter}'" if chat_filter else (f"last {hours}h" if hours else "unread"),
        "timezone": cfg.timezone,
        "me": {"id": me.id, "name": utils.get_display_name(me), "username": uname(me)},
    }
    return triage.finalize(entries, meta)


def save_snapshot(report: dict, out_dir: Path = CACHE) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    js, txt = out_dir / "latest.json", out_dir / "latest.txt"
    js.write_text(json.dumps(report, ensure_ascii=False, indent=1), "utf-8")
    txt.write_text(triage.render_text(report), "utf-8")
    for f in (js, txt):
        os.chmod(f, 0o600)
    return txt


# ---------------------------------------------------------------- mentions, context, search

async def fetch_mentions(client, cfg: triage.Config, chats: list[Chat], days: float = 14,
                         per_chat: int = 50) -> list[dict]:
    """Every @mention of you and reply to your messages in groups active in the last `days`."""
    tz = ZoneInfo(cfg.timezone)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    out: list[dict] = []
    for c in chats:
        if c.kind != "group" or not c.date or c.date < cutoff:
            continue
        if triage.match_any(cfg.ignore_chats, id=c.id, username=c.username, title=c.name):
            continue
        msgs = []
        async for m in client.iter_messages(c.entity, limit=per_chat,
                                            filter=types.InputMessagesFilterMyMentions()):
            if m.date < cutoff:
                break
            if not m.out and not isinstance(m, types.MessageService):
                msgs.append(m)
        if not msgs:
            continue
        mine = await my_reply_targets(client, c.entity, msgs)
        read_upto = getattr(c.dialog.dialog, "read_inbox_max_id", 0) or 0
        for m in msgs:
            item = to_dict(m, c.entity, tz, 4000, set(mine))
            target = mine.get(m.id)
            item.update({
                "key": f"{c.id}:{m.id}",
                "chat": {"id": c.id, "name": c.name, "muted": c.muted, "link": chat_link(c.entity),
                         "photo": photo_id(c.entity), "kind": c.kind},
                "kind": "reply" if target else "mention",
                "replying_to": (target.message or media_kind(target) or "")[:300] if target else None,
                "unread": m.id > read_upto,
                "ts": m.date.timestamp(),
            })
            out.append(item)
    out.sort(key=lambda x: x["ts"], reverse=True)
    return out


async def message_context(client, cfg: triage.Config, chat: Chat, msg_id: int,
                          before: int = 6, after: int = 4) -> dict:
    tz = ZoneInfo(cfg.timezone)
    e = chat.entity
    target = await client.get_messages(e, ids=msg_id)
    if target is None:
        raise LookupError(f"message {msg_id} not found in {chat.name}")
    older = await client.get_messages(e, limit=before, offset_id=msg_id)
    newer = [m async for m in client.iter_messages(e, limit=after, min_id=msg_id, reverse=True)]
    parent = None
    rt = reply_target(target)
    if rt:
        p = await client.get_messages(e, ids=rt)
        parent = to_dict(p, e, tz, 1500) if p else None
    conv = lambda ms: [to_dict(m, e, tz, 1500) for m in ms
                       if m and not isinstance(m, types.MessageService)]
    return {"chat": chat.info(), "message": to_dict(target, e, tz, 4000), "replying_to": parent,
            "before": conv(reversed(older)), "after": conv(newer)}


async def recent_messages(client, cfg: triage.Config, chat: Chat, limit: int = 40,
                          hours: float | None = None) -> list[dict]:
    tz = ZoneInfo(cfg.timezone)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours) if hours else None
    msgs = []
    async for m in client.iter_messages(chat.entity, limit=limit):
        if cutoff and m.date < cutoff:
            break
        if not isinstance(m, types.MessageService):
            msgs.append(m)
    mine = set(await my_reply_targets(client, chat.entity, msgs))
    return [to_dict(m, chat.entity, tz, 1500, mine) for m in reversed(msgs)]


async def chat_window(client, cfg: triage.Config, chat: Chat, *, limit: int = 60,
                      around: int | None = None, before: int | None = None, topic: int | None = None) -> dict:
    """A slice of a chat for the web app: the latest messages, the ones around a message
    (to jump to a mention or search hit), or older ones (scrolling up)."""
    tz = ZoneInfo(cfg.timezone)
    e = chat.entity
    if topic and chat.forum:
        return await _topic_window(client, cfg, chat, topic, limit=limit, around=around, before=before)
    newer = []
    if around:
        half = max(limit // 2, 10)
        older = await client.get_messages(e, limit=half, offset_id=around + 1)  # includes `around`
        newer = [m async for m in client.iter_messages(e, limit=half, min_id=around, reverse=True)]
        has_older, has_newer = len(older) == half, len(newer) == half
    else:
        older = await client.get_messages(e, limit=limit, offset_id=before or 0)
        has_older, has_newer = len(older) == limit, bool(before)
    raw = [m for m in [*reversed(older), *newer] if m and not isinstance(m, types.MessageService)]
    mine = set(await my_reply_targets(client, e, raw))
    return {"messages": [to_dict(m, e, tz, 4000, mine) for m in raw],
            "has_older": has_older, "has_newer": has_newer}


async def _topic_window(client, cfg, chat: Chat, topic: int, *, limit: int, around: int | None, before: int | None) -> dict:
    """Messages of one forum topic. Named topics are threads (reply_to=topic); General has no
    thread, so it's read from the whole group and filtered."""
    tz = ZoneInfo(cfg.timezone)
    e = chat.entity
    general = topic == GENERAL_TOPIC
    scope = {} if general else {"reply_to": topic}
    keep = (lambda m: topic_of(m) == GENERAL_TOPIC) if general else (lambda m: True)
    want = limit * (4 if general else 1)  # General shares the group's history with every topic
    newer = []
    if around:
        half = max(limit // 2, 10)
        older = [m async for m in client.iter_messages(e, limit=want // 2 + 1, offset_id=around + 1, **scope)]
        newer = [m async for m in client.iter_messages(e, limit=want // 2, min_id=around, reverse=True, **scope)]
        has_older, has_newer = len(older) > half, len(newer) >= half
    else:
        older = [m async for m in client.iter_messages(e, limit=want, offset_id=before or 0, **scope)]
        has_older, has_newer = len(older) >= want, bool(before)
    raw = [m for m in [*reversed(older), *newer] if m and not isinstance(m, types.MessageService) and keep(m)]
    if not around:
        raw = raw[-limit:]
    mine = set(await my_reply_targets(client, e, raw))
    return {"messages": [to_dict(m, e, tz, 4000, mine) for m in raw], "has_older": has_older, "has_newer": has_newer}


async def forum_topics(client, chat: Chat) -> list[dict]:
    """The topics of a forum group, with their own unread and mention counts."""
    out, offset_date, offset_id, offset_topic = [], None, 0, 0
    for _ in range(5):  # up to 500 topics
        r = await client(GetForumTopicsRequest(peer=chat.entity, offset_date=offset_date, offset_id=offset_id,
                                               offset_topic=offset_topic, limit=100))
        dates = {m.id: m.date for m in r.messages}
        batch = [t for t in r.topics if isinstance(t, types.ForumTopic)]
        for t in batch:
            last = dates.get(t.top_message) or t.date
            out.append({"id": t.id, "title": t.title, "unread_count": t.unread_count,
                        "unread_mentions": t.unread_mentions_count, "read_upto": t.read_inbox_max_id,
                        "top_message": t.top_message, "last_ts": last.timestamp() if last else 0,
                        "closed": bool(t.closed), "pinned": bool(t.pinned), "hidden": bool(t.hidden)})
        if len(r.topics) < 100 or not batch:
            break
        tail = batch[-1]
        offset_topic, offset_id = tail.id, tail.top_message
        offset_date = dates.get(tail.top_message) or tail.date
    return out


async def read_mentions(client, chat: Chat, msg_ids: list[int]) -> None:
    """Clear Telegram's @-mention mark on these messages only (Slack: you saw the mention),
    without marking the rest of the chat read."""
    from telethon.tl.functions import channels as fch, messages as fms
    if isinstance(chat.entity, types.Channel):
        await client(fch.ReadMessageContentsRequest(channel=chat.entity, id=msg_ids))
    else:
        await client(fms.ReadMessageContentsRequest(id=msg_ids))
    d = chat.dialog
    d.unread_mentions_count = max(0, (d.unread_mentions_count or 0) - len(msg_ids))


async def read_topic(client, chat: Chat, topic: int, max_id: int) -> None:
    """Mark one topic read (Esc in a topic, like Slack marking one channel read)."""
    await client(ReadDiscussionRequest(peer=chat.entity, msg_id=topic, read_max_id=max_id))


MAX_TEXT = 4096  # Telegram's limit for one text message


# Names read as the language on a ```sql line. Any other first line is part of the code, so a
# one-word line you typed is never swallowed.
CODE_LANGS = set("bash c cpp cs csharp css csv curl diff dockerfile go graphql html http ini java javascript js json jsx "
                 "kotlin lua makefile markdown md php powershell proto python py ruby rust sh shell sql swift text toml ts "
                 "tsx txt typescript xml yaml yml zsh".split())
FENCE = re.compile(r"```(?=[^`])([\s\S]+?)```")


class ComposerMarkdown:
    """Telegram markdown as the composer writes it (**bold**, __italic__, ~~strike~~, `code`,
    ```block```, [text](url)) plus ++underline++ for Slack's ⌘U."""
    DELIMITERS = {**tmd.DEFAULT_DELIMITERS, "++": types.MessageEntityUnderline}

    @staticmethod
    def parse(text):
        langs = []

        def fence(m):  # ```sql⏎code⏎``` -> the code alone; Telethon would keep "sql" and the line breaks in it
            first, nl, rest = m[1].partition("\n")
            lang = first.strip().lower()
            known = bool(nl) and lang in CODE_LANGS
            body = (rest if nl and (known or not lang) else m[1]).removesuffix("\n")
            if not body.strip():
                langs.append("")
                return m[0]
            langs.append(lang if known else "")
            return f"```{body}```"

        text, entities = tmd.parse(FENCE.sub(fence, text), delimiters=ComposerMarkdown.DELIMITERS)
        blocks = [e for e in entities if isinstance(e, types.MessageEntityPre)]
        if len(blocks) == len(langs):
            for e, lang in zip(sorted(blocks, key=lambda e: e.offset), langs):
                e.language = lang
        # [😀](emoji/123) from the emoji picker becomes a Telegram custom emoji (needs Premium to show)
        out = []
        for e in entities:
            url = getattr(e, "url", "") or ""
            if isinstance(e, types.MessageEntityTextUrl) and url.startswith("emoji/") and url[6:].isdigit():
                out.append(types.MessageEntityCustomEmoji(offset=e.offset, length=e.length, document_id=int(url[6:])))
            else:
                out.append(e)
        return text, out

    @staticmethod
    def unparse(text, entities):
        """The markdown you'd type to get this message: what the edit box starts from, so saving an
        edit keeps its code, bold, links and tags."""
        s = add_surrogate(text or "")
        marks = {types.MessageEntityBold: "**", types.MessageEntityItalic: "__", types.MessageEntityStrike: "~~",
                 types.MessageEntityUnderline: "++", types.MessageEntityCode: "`"}
        ins = []  # (position, closing first, size, mark): at one position, closings come first, inner ones before outer
        for e in entities or []:
            if isinstance(e, types.MessageEntityPre):
                lang = (e.language or "").lower()
                pair = (f"```{lang if lang in CODE_LANGS else ''}\n", "\n```")
            elif type(e) in marks:
                pair = (marks[type(e)],) * 2
            elif isinstance(e, types.MessageEntityTextUrl):
                pair = ("[", f"]({add_surrogate(e.url)})")
            elif isinstance(e, types.MessageEntityMentionName):
                pair = ("[", f"](tg://user?id={e.user_id})")
            elif isinstance(e, types.MessageEntityCustomEmoji):
                pair = ("[", f"](emoji/{e.document_id})")
            else:
                continue
            end = e.offset + e.length
            ins.append((e.offset, 1, -e.length, pair[0]))
            ins.append((end, 0, e.length, pair[1]))
        out, pos = [], 0
        for at, _, _, mark in sorted(ins, key=lambda x: x[:3]):
            out += [s[pos:at], mark]
            pos = at
        return del_surrogate("".join(out) + s[pos:])


async def send_text(client, cfg: triage.Config, chat: Chat, text: str, reply_to: int | None = None) -> dict:
    """Send one text message as the user. Only called from the web app's composer."""
    await ensure_mentionable(client, chat, text)
    msg = await client.send_message(chat.entity, text, reply_to=reply_to, parse_mode=ComposerMarkdown)
    return to_dict(fix_sent_reply(msg), chat.entity, ZoneInfo(cfg.timezone), MAX_TEXT)


def fix_sent_reply(msg):
    """In DMs and basic groups Telegram answers a send with a short update, and Telethon then puts
    the request's InputReplyToMessage on the message instead of a MessageReplyHeader. Without this
    the reply looks like a plain message, and the app shows a thread reply in the channel."""
    r = msg.reply_to
    if isinstance(r, types.InputReplyToMessage):
        msg.reply_to = types.MessageReplyHeader(reply_to_msg_id=r.reply_to_msg_id, reply_to_top_id=r.top_msg_id,
                                                forum_topic=bool(r.top_msg_id))
    return msg


async def mark_unread(client, chat: Chat) -> None:
    """Slack's ⌥-click / U: Telegram can only mark a whole chat unread, so that's what happens."""
    peer = types.InputDialogPeer(await client.get_input_entity(chat.entity))
    await client(MarkDialogUnreadRequest(peer=peer, unread=True))
    chat.dialog.dialog.unread_mark = True


async def save_to_saved(client, chat: Chat, msg_id: int) -> None:
    """Slack's "save a message" (A): forward it to your Saved Messages."""
    await client.forward_messages("me", msg_id, from_peer=chat.entity)


# ---------------------------------------------------------------- message actions (Slack's E, Delete, F, P, R, M, ⌘Z, ⌘O)
# Every one of these is only ever triggered by the user in the web app, never by the agent.

async def edit_text(client, cfg: triage.Config, chat: Chat, msg_id: int, text: str) -> dict:
    await ensure_mentionable(client, chat, text)
    msg = await client.edit_message(chat.entity, msg_id, text, parse_mode=ComposerMarkdown)
    return to_dict(msg, chat.entity, ZoneInfo(cfg.timezone), MAX_TEXT)


async def delete_own(client, chat: Chat, msg_id: int) -> None:
    """Delete (or unsend) a message the user sent, for everyone."""
    m = await client.get_messages(chat.entity, ids=msg_id)
    if not m or not m.out:
        raise PermissionError("you can only delete your own messages here")
    await client.delete_messages(chat.entity, [msg_id], revoke=True)


async def forward_to(client, src: Chat, msg_id: int, dst: Chat) -> None:
    await client.forward_messages(dst.entity, msg_id, from_peer=src.entity)


async def set_pinned(client, chat: Chat, msg_id: int, pinned: bool) -> None:
    if pinned:
        await client.pin_message(chat.entity, msg_id, notify=False)
    else:
        await client.unpin_message(chat.entity, msg_id)


_REACTIONS: dict = {}  # Telegram's reaction list (changes rarely) and each chat's allowed set, cached


async def reaction_choices(client, chat: Chat, premium: bool) -> dict:
    """The reactions you can really use in this chat, like Telegram's picker: your top ones first, then all.

    Telegram only takes its own reaction list (premium-only ones need Premium), and a group admin can narrow
    it to a few or turn reactions off. Anything else is refused, so the app must not offer it.
    """
    now = time.time()
    g = _REACTIONS.get("global")
    if not g or now - g[0] > 6 * 3600:
        av = await client(GetAvailableReactionsRequest(hash=0))
        top = await client(GetTopReactionsRequest(limit=30, hash=0))
        g = (now, [(r.reaction, r.premium) for r in av.reactions if not r.inactive],
             [r.emoticon for r in getattr(top, "reactions", []) if isinstance(r, types.ReactionEmoji)])
        _REACTIONS["global"] = g
    _, everything, top = g
    usable = [e for e, prem in everything if premium or not prem]
    key = ("chat", chat.id)
    c = _REACTIONS.get(key)
    if not c or now - c[0] > 600:
        allowed = None  # None = Telegram's whole list
        e = chat.entity
        if isinstance(e, (types.Channel, types.Chat)):
            full = await (client(GetFullChannelRequest(e)) if isinstance(e, types.Channel) else client(GetFullChatRequest(e.id)))
            ar = full.full_chat.available_reactions
            if isinstance(ar, types.ChatReactionsSome):
                allowed = [r.emoticon for r in ar.reactions if isinstance(r, types.ReactionEmoji)]
            elif ar is None or isinstance(ar, types.ChatReactionsNone):
                allowed = []
        c = (now, allowed)
        _REACTIONS[key] = c
    allowed = c[1]
    all_ = usable if allowed is None else [e for e in allowed if e in {x for x, _ in everything}]
    ok = set(all_)
    quick = [e for e in top if e in ok][:12]
    quick += [e for e in all_ if e not in quick][: 12 - len(quick)]
    return {"quick": quick, "all": all_, "limited": allowed is not None, "premium": premium}


async def react(client, chat: Chat, msg_id: int, emoji: str | None) -> None:
    """Add (or with None, remove) your reaction."""
    reaction = [types.ReactionEmoji(emoticon=emoji)] if emoji else []
    await client(SendReactionRequest(peer=chat.entity, msg_id=msg_id, reaction=reaction))


def _reaction_label(r) -> str:
    return getattr(r, "emoticon", None) or ("★" if isinstance(r, types.ReactionCustomEmoji) else "⭐" if isinstance(r, types.ReactionPaid) else "?")


async def reactors(client, chat: Chat, msg_id: int) -> list[dict]:
    """Who reacted to a message, and with what (Slack: hover a reaction). Telegram shares this in
    groups and DMs; in some big groups and channels it keeps the list private."""
    from telethon.tl.functions.messages import GetMessageReactionsListRequest
    out = []
    my_id = getattr(await client.get_me(input_peer=True), "user_id", None)
    try:
        res = await client(GetMessageReactionsListRequest(peer=chat.entity, id=msg_id, limit=100))
        users = {u.id: u for u in res.users}
        for r in res.reactions:
            u = users.get(getattr(r.peer_id, "user_id", None))
            if u:
                out.append(_person(u) | {"emoji": _reaction_label(r.reaction), "me": u.id == my_id})
        return out
    except Exception:  # noqa: BLE001 - DMs and small chats: Telegram puts the recent ones on the message
        pass
    m = await client.get_messages(chat.entity, ids=msg_id)
    rs = getattr(m, "reactions", None) if m else None
    if not rs:
        return out
    for r in rs.recent_reactions or []:
        uid = getattr(r.peer_id, "user_id", None)
        if uid:
            try:
                u = await client.get_entity(uid)
            except Exception:  # noqa: BLE001
                continue
            out.append(_person(u) | {"emoji": _reaction_label(r.reaction), "me": u.id == my_id})
    if not out and isinstance(chat.entity, types.User):  # a DM without recent_reactions: you and/or them
        me = await client.get_me()
        for res in rs.results:
            mine = res.chosen_order is not None
            if mine:
                out.append(_person(me) | {"emoji": _reaction_label(res.reaction), "me": True})
            if res.count > (1 if mine else 0):
                out.append(_person(chat.entity) | {"emoji": _reaction_label(res.reaction), "me": False})
    if not out:
        raise PermissionError("Telegram keeps the list of who reacted private in this chat")
    return out


async def top_peers(client) -> dict[int, float]:
    """Telegram's own ranking of the people and groups you use most (contacts.getTopPeers), as 0..1
    per peer. Empty if you turned off "suggest frequent contacts" in Telegram."""
    from telethon.tl.functions.contacts import GetTopPeersRequest
    res = await client(GetTopPeersRequest(correspondents=True, groups=True, channels=True, phone_calls=True,
                                          forward_users=True, forward_chats=True, offset=0, limit=100, hash=0))
    if not isinstance(res, types.contacts.TopPeers):
        return {}
    weight = {types.TopPeerCategoryCorrespondents: 1.0, types.TopPeerCategoryGroups: 1.0, types.TopPeerCategoryPhoneCalls: 0.8,
              types.TopPeerCategoryChannels: 0.6, types.TopPeerCategoryForwardUsers: 0.5, types.TopPeerCategoryForwardChats: 0.5}
    out: dict[int, float] = {}
    for cat in res.categories:
        w = weight.get(type(cat.category), 0.4)
        peers = sorted(cat.peers, key=lambda p: -p.rating)
        for rank, tp in enumerate(peers):
            pid = utils.get_peer_id(tp.peer)
            out[pid] = max(out.get(pid, 0.0), w * (1 - rank / max(len(peers), 1)))  # by rank: ratings aren't comparable
    return out


async def remind(client, cfg: triage.Config, chat: Chat, msg_id: int, minutes: int) -> datetime:
    """Slack's reminder (M): a scheduled message to your Saved Messages, Telegram's own reminders."""
    m = await client.get_messages(chat.entity, ids=msg_id)
    when = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    who = "you" if m and m.out else (utils.get_display_name(m.sender) if m and m.sender else chat.name)
    text = f"⏰ Reminder · {chat.name}\n{who}: {(m.message or media_kind(m) or '') if m else ''}"[:3500]
    link = msg_link(chat.entity, msg_id)
    await client.send_message("me", text + (f"\n{link}" if link else ""), schedule=when, link_preview=False)
    return when


async def send_upload(client, cfg: triage.Config, chat: Chat, data: bytes, filename: str, caption: str = "",
                      reply_to: int | None = None) -> dict:
    import io
    f = io.BytesIO(data)
    f.name = filename
    if caption:
        await ensure_mentionable(client, chat, caption)
    msg = await client.send_file(chat.entity, f, caption=caption or None, parse_mode=ComposerMarkdown, reply_to=reply_to)
    return to_dict(fix_sent_reply(msg), chat.entity, ZoneInfo(cfg.timezone), MAX_TEXT)


def last_seen(status) -> str | None:
    if isinstance(status, types.UserStatusOnline):
        return "online"
    if isinstance(status, types.UserStatusOffline) and status.was_online:
        return "last seen " + status.was_online.astimezone().strftime("%d/%m %H:%M")
    return {types.UserStatusRecently: "last seen recently", types.UserStatusLastWeek: "last seen within a week",
            types.UserStatusLastMonth: "last seen within a month"}.get(type(status))


async def get_profile(client, entity) -> dict:
    """A person's (or group's) profile card: name, @username, bio/description, last seen."""
    out = {"peer": utils.get_peer_id(entity), "name": utils.get_display_name(entity) or "?", "username": uname(entity),
           "photo": photo_id(entity), "about": None, "kind": "user"}
    try:
        if isinstance(entity, types.User):
            full = await client(GetFullUserRequest(entity))
            out.update(about=full.full_user.about or "", kind="bot" if entity.bot else "user", me=bool(entity.is_self),
                       status=last_seen(entity.status), phone=f"+{entity.phone}" if entity.phone else None,
                       common_chats=full.full_user.common_chats_count)
        elif isinstance(entity, types.Channel):
            full = await client(GetFullChannelRequest(entity))
            out.update(about=full.full_chat.about or "", kind="group" if entity.megagroup else "channel",
                       members=full.full_chat.participants_count)
        elif isinstance(entity, types.Chat):
            full = await client(GetFullChatRequest(entity.id))
            out.update(about=full.full_chat.about or "", kind="group", members=entity.participants_count)
    except Exception as exc:  # noqa: BLE001 - e.g. a "min" user seen only in a group: name and photo still show
        out["error"] = str(exc)
    return out


async def get_bio(client) -> str:
    full = await client(GetFullUserRequest("me"))
    return full.full_user.about or ""


async def set_bio(client, about: str) -> None:
    """Slack's "set your status" (⌘⇧Y): the closest Telegram has is your bio."""
    await client(UpdateProfileRequest(about=about))


# ---------------------------------------------------------------- folders (Slack's workspaces)

def _peer_key(p) -> int | None:
    try:
        return utils.get_peer_id(p)
    except Exception:  # noqa: BLE001
        return None


async def folders(client, chats: list[Chat]) -> list[dict]:
    """Telegram chat folders, each with the chat ids it contains (the app treats them like
    Slack workspaces: ⌘⇧S, Ctrl+Tab, ⌘1…9)."""
    res = await client(GetDialogFiltersRequest())
    filters = getattr(res, "filters", res)
    out = [{"id": 0, "title": "All chats", "emoji": "", "chats": [c.id for c in chats]}]
    for f in filters:
        if isinstance(f, types.DialogFilterDefault):
            continue
        title = getattr(f.title, "text", f.title)
        include = {_peer_key(p) for p in f.include_peers} | {_peer_key(p) for p in f.pinned_peers}
        exclude = {_peer_key(p) for p in getattr(f, "exclude_peers", [])}
        ids = []
        for c in chats:
            if c.id in exclude:
                continue
            ok = c.id in include
            if not ok and isinstance(f, types.DialogFilter):
                e = c.entity
                is_user = isinstance(e, types.User)
                ok = ((f.contacts and is_user and not e.bot and bool(e.contact))
                      or (f.non_contacts and is_user and not e.bot and not e.contact)
                      or (f.groups and c.kind == "group")
                      or (f.broadcasts and c.kind == "channel")
                      or (f.bots and c.kind == "bot"))
                if ok and ((f.exclude_muted and c.muted) or (f.exclude_archived and c.archived)
                           or (f.exclude_read and not c.dialog.unread_count and not c.dialog.unread_mentions_count)):
                    ok = False
            if ok:
                ids.append(c.id)
        out.append({"id": f.id, "title": title, "emoji": getattr(f, "emoticon", None) or "", "chats": ids})
    return out


async def search(client, cfg: triage.Config, query: str, chat: Chat | None = None,
                 days: float | None = None, limit: int = 30) -> list[dict]:
    tz = ZoneInfo(cfg.timezone)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days) if days else None
    out = []
    async for m in client.iter_messages(chat.entity if chat else None, search=query, limit=limit):
        if cutoff and m.date < cutoff:
            break
        if isinstance(m, types.MessageService):
            continue
        ent = chat.entity if chat else (m.chat or await m.get_chat())
        item = to_dict(m, ent, tz, 600)
        item["chat"] = {"id": m.chat_id, "name": utils.get_display_name(ent) if ent else "?",
                        "photo": photo_id(ent), "kind": "dm" if isinstance(ent, types.User) else "group"}
        if ent:
            remember(ent)
        out.append(item)
    return out
