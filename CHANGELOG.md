# Changelog

## 1.2.0 — 2026-12-28

Code finally looks like code, you can see who is typing, and a small group can read as one
conversation instead of threads.

### New

- **Inline code and code blocks.** `code` and fenced blocks show in a monospace font, with the
  language on top when the sender named one. Long lines scroll sideways, and hovering a block shows a
  copy button. Backticks that a bot sent as plain characters are shown as code too.

![The same three messages: plain text in 1.1.1, inline code and SQL and JSON blocks in 1.2.0](docs/screenshots/1.2.0/code.png)

- **Who is typing.** "Marco Rossi is typing…" shows under the message box, live, in groups, topics and
  DMs. It also says when someone is recording a voice message or sending a photo, video or file.

![Marco Rossi is typing, under the message box](docs/screenshots/1.2.0/typing.png)

- **Threads off for one group.** Right-click a group in the sidebar → **Turn off threads here** (or
  `⌘K` → "threads" while the group is open). Its replies show inline, **Reply** uses the main message
  box, and the group leaves the Threads view and its badge. Mentions and replies to you still notify.

![The same group with threads on, and with threads off](docs/screenshots/1.2.0/threads-off.png)

### Changed

- **Inline replies always name both people.** Every reply shown in the channel has its sender's name and
  "replying to **X**: …". Before, a reply right after the same person's message could hide the name.
- **A language after the opening fence is sent as the language.** A first line like `sql` or `json` no
  longer ends up inside the code. Any other first line stays part of the code.

### Fixed

- **Editing a message keeps its formatting.** The edit box used to start from plain text, so saving
  removed code, bold and links. It now starts from the text as you would type it.

### API

- Messages carry `codes`: `[offset, length, language]` (UTF-16 units; `language` is `null` for inline
  code). Your own formatted messages also carry `src`, their markdown source.
- `GET /api/events` has a new `typing` event: `chat_id`, `peer`, `name`, `doing` (`null` when they stop)
  and `topic_id`.

### Notes

- Running from the repo: `git pull`, **restart the server**, then reload AhaSlack with `⌘R`.
- Using the installed desktop app: rebuild it (`npm run dmg` or `npm run install-app` in `electron/`),
  because it carries its own copy of the code.
- Mentions and Threads keep a saved copy of older messages, so code in those can still show as plain
  text there. Open the message in its chat to see it formatted.
- Bold, italic and strikethrough are not shown in messages yet.
- The screenshots come from demo mode (`/?demo`, made-up people).

## 1.1.1 — 2026-12-28

A bug-fix release: an open chat now looks the same while you talk as it does after a reload.
All four bugs were there since the first version (November 2026) and are fixed in 1.1.1.

### Fixed

**1. Messages you send now group right away.** Several messages sent in a row each showed your avatar, name and time, and only grouped after a reload. Now they group under one header as you send them (same sender, within 5 minutes).

![Four messages sent in a row: four headers in 1.1.0, one header in 1.1.1](docs/screenshots/1.1.1/sent-messages.png)

**2. Messages you receive group right away too.** The same bug hit messages that arrived while the chat was open.

![Three messages arriving live: three headers in 1.1.0, one header in 1.1.1](docs/screenshots/1.1.1/incoming-messages.png)

**3. The day divider shows without a reload.** The first message of a new day appeared under the previous day's messages, with no **Today** divider until you reloaded.

![The first message of the day: no divider in 1.1.0, a Today divider in 1.1.1](docs/screenshots/1.1.1/day-divider.png)

**4. A sent message can't show twice.** If Telegram's live update arrived before the reply to your send, the message was added to the chat twice on screen (it was sent only once).

![One message sent: shown twice in 1.1.0, once in 1.1.1](docs/screenshots/1.1.1/duplicate-message.png)

### Notes

- The screenshots come from demo mode (`/?demo`, made-up people), with the same steps run on 1.1.0 and 1.1.1.
  Bug 4 depends on timing, so the test forced the live update to arrive first.
- Running from the repo: `git pull`, then reload AhaSlack with `⌘R`. The server needs no restart.
- Using the installed desktop app: rebuild it (`npm run dmg` or `npm run install-app` in `electron/`),
  because it carries its own copy of the code.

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
