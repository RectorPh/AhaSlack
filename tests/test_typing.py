"""Typing updates from Telegram become "typing" events for the page."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from telethon import types  # noqa: E402

from live import Live  # noqa: E402


def run(*updates):
    names = {7: types.User(id=7, first_name="Ann")}
    chats = {-50: NS(id=-50, forum=False, entity=None), -1009: NS(id=-1009, forum=True, entity=None), 7: NS(id=7, forum=False, entity=names[7])}

    async def get_entity(peer):
        return names[peer]  # KeyError: can't be looked up

    live = Live(NS(client=NS(get_entity=get_entity), chat_by_id=chats.get, me=NS(id=1)))
    live.subscribers.add(asyncio.Queue())
    out = []
    live.publish = out.append

    async def go():
        for u in updates:
            await live.on_typing(u)
    asyncio.run(go())
    return out


def test_group_dm_and_topic():
    typing = types.SendMessageTypingAction()
    a, b, c = run(types.UpdateChatUserTyping(50, types.PeerUser(7), typing), types.UpdateUserTyping(7, typing),
                  types.UpdateChannelUserTyping(9, types.PeerUser(8), types.SendMessageUploadPhotoAction(0), top_msg_id=33))
    assert (a["chat_id"], a["peer"], a["name"], a["doing"], a["topic_id"]) == (-50, 7, "Ann", "typing", None)
    assert (b["chat_id"], b["name"]) == (7, "Ann")
    assert (c["chat_id"], c["name"], c["doing"], c["topic_id"]) == (-1009, "Someone", "sending a photo", 33)


def test_stop_yourself_and_unknown_chats():
    typing = types.SendMessageTypingAction()
    out = run(types.UpdateChatUserTyping(50, types.PeerUser(7), types.SendMessageCancelAction()),
              types.UpdateChatUserTyping(50, types.PeerUser(1), typing), types.UpdateChatUserTyping(51, types.PeerUser(7), typing))
    assert [e["doing"] for e in out] == [None]
