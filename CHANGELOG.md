# Changelog

## 1.1.0 — 2026-12-20

AhaSlack now picks up where you left off, shows people's profiles, lets you really look at pictures,
and only offers reactions Telegram will accept.

### New

- **Profile cards.** Click an avatar or a name in a message, your own avatar at the bottom of the rail,
  or the avatar in a DM header. The card shows the big profile photo, name, @username, last seen, bio and
  groups in common (for a group: its description and member count), with **Message**, **Copy @username**
  and **Open in Telegram**. On your own card, **Edit bio**. Click the photo to see it full size.
- **Image viewer with zoom.** Pictures now open filling the window instead of a small box in the middle.
  Zoom with a trackpad pinch, ⌘-scroll, the **− / % / +** buttons, `+` / `−`, or a double-click on the
  spot you want; drag (or scroll) to pan when zoomed. `0` fits the window, `1` shows actual size.
  **⛶ Full screen** (or `F`) uses the whole display. A click on the dark area still closes it.
- **Copy link on every message** (`⋯` menu, or `L`). Supergroups and channels copy the usual `t.me` link.
  DMs and small groups have no message links in Telegram, so they copy an AhaSlack link
  (`http://127.0.0.1:8765/#msg/<chat>/<message>`) that opens the message in AhaSlack and that an agent
  can resolve with `GET /api/context/<chat>/<message>`.
- **Reopen where you left off.** A reload or a relaunch brings back the last chat or topic, the open
  thread, or the view you were on (Mentions, Threads, All unreads, Search, More, Files) instead of
  always starting in Inbox Manager. An AhaSlack message link wins over this.
- **Files as download cards.** Documents (xlsx, pdf, zip, audio…) show as a card with name and size;
  click to download. Files are cached after the first download (up to 200 MB each).

### Changed

- **The react picker matches Telegram.** It asks Telegram which reactions the chat accepts: your most
  used reactions first, then **More reactions** for the full list. A group that limits reactions shows
  only its set; a group with reactions off says so. Before, the picker had a fixed list, and 😂, 😮, ✅
  and ❤️ were refused by Telegram. ❤ now shows as a red heart in the picker and on reaction chips.
- **Simpler rail.** The decorative "A" tile is gone, and the folder switcher only shows when you have
  Telegram folders to switch between (`⌘⇧S` says so when you have none).

### API

- `GET /api/profile/{peer}`: profile card data (name, @username, bio or description, last seen, phone
  when shared, groups in common, members).
- `GET /api/avatar/{peer}?big=1`: the 640 px profile photo (the default stays 160 px).
- `GET /api/chat/{chat_id}/reactions`: the reactions this chat accepts (`quick`, `all`, `limited`).
- `GET /api/file/{chat_id}/{msg_id}`: a message's document.

### Notes

- Right after the server starts it rescans Telegram for a few minutes; during that time a profile's bio
  can take 10–20 s to appear (the card shows the name and photo at once).
