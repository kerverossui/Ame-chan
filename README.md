# Ame Companion App

A self-hosted AI companion chat. It runs on your own computer, talks to the
LLM provider you choose (Grok, Qwen, DeepSeek or GPT, with your own API key)
and keeps everything (chat, memory, settings) in local files. No cloud
backend, no account, no telemetry.

The character is defined in plain-text files (`character.md`, `canon.md`)
that you can read and edit; none of her personality lives in code.

It is built for **one person**, not as a multi-user service.

---

## 1. Requirements

- Python 3.10+ (on Windows, `start.bat` installs it for you if it's missing)
- About 1 GB of disk space, mostly for the local embedding model and
  CPU-only PyTorch
- An API key for at least one of: [xAI/Grok](https://x.ai),
  [Alibaba/Qwen](https://dashscope.aliyun.com),
  [DeepSeek](https://platform.deepseek.com) or
  [OpenAI/GPT](https://platform.openai.com). Providers can be added or
  switched later from Settings, without restarting.

---

## 2. Install and run

**Windows:** double-click `start.bat`.
**macOS / Linux:** run `./start.sh`.

That opens the launcher (`ame_launcher.py`, plain Tkinter, nothing to
install first):

1. **Boot screen.** While it types, it checks Python, the virtual
   environment, the dependencies and the memory model.
2. **Setup**, only if something is missing: creates `venv/`, installs the
   dependencies and downloads the embedding model, with a progress bar per
   step. The first time is about 1 GB of downloads. If a step fails you get
   **RETRY** and **VIEW LOG** (`logs/install.log`).
3. **LAUNCH** starts the server and opens **http://127.0.0.1:8000** in your
   browser. **RESTART** reloads it, **VIEW LOG** opens `logs/server.log`,
   **SPRITES** opens the sprite manager. Closing the window stops Ame.

The launcher is in English, Spanish or Italian (switch in the bottom-right
corner; the choice is saved in `.installer_lang`).

On Windows, if `start.bat` can't find Python 3.10+, it installs Python 3.12
for your user only (no admin rights; winget, or the official installer) and
carries on. `start.bat console` runs the launcher with a console window, for
troubleshooting. On a Linux without Tkinter, `start.sh` falls back to
`install.py`, which also works on its own.

The first time you open the app, a welcome wizard asks for the theme
(two big previews: dark, the default, or light), your language, your
profile (name, gender, bio, likes, dislikes, birthday — all but the name
optional) and the AI engine with its API key.

**Embedding model.** The first start downloads
`paraphrase-multilingual-MiniLM-L12-v2` (about 470 MB), used for memory
search. The server waits for it before accepting messages; after that it's
cached and startup is instant.

### Remote access (phone, another PC)

By default the server only listens on this computer (`127.0.0.1`), because
the app holds your API keys and every message spends your credit.

Turn on **REMOTE ACCESS** in the launcher and it also listens on your
network. The launcher shows the address (e.g. `http://192.168.1.8:8000`) and
an **access key**. On the other device, open the address and type the key
once (a cookie keeps it logged in for a year), or scan the QR code, which
carries the key in the link. API keys are never sent to the browser, on any
device; they show masked in Settings. The first time, Windows Firewall asks about Python:
allow it on **private** networks.

Outside your home network, use a tunnel such as Tailscale, or run Ame on a
server.

### Running on a server

```
export AME_HOST=0.0.0.0
export AME_ACCESS_KEY="a-long-random-key"
python install.py      # creates venv/, installs everything, starts the server
```

Afterwards `./start.sh` (with the same variables) or
`venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000` starts it directly;
`AME_PORT` changes the port. Without `AME_ACCESS_KEY`, remote requests get a
page saying remote access is off. If you reach the server by a domain name
(not an IP), list it in `AME_ALLOWED_HOSTS` (comma-separated), e.g.
`AME_ALLOWED_HOSTS=ame.example.com`; requests for any other name are refused,
which blocks DNS-rebinding attacks from web pages open in your browser. Requests that come through a reverse proxy
are always treated as remote; `AME_TRUST_LOCALHOST=0` requires the key for
everyone. Over the internet, put HTTPS in front.

---

## 3. Using the app

- **Replies stream in** as they're written. When a reply is finished, the
  app checks its language (and, if you turned on the line editor, polishes
  a few lines), then swaps in the final text.
- **▶ Continue** extends Ame's last reply once; the reply and its
  continuation each get a sprite, and the two take turns in a loop.
- **↻ Regenerate** writes a new reply to your last message. Earlier versions
  are kept (up to 10) and **‹ 2 / 3 ›** switches between them; the version on
  screen is the one the next turn and the memory see. If a regeneration
  fails, the previous reply is put back.
- **🌙/☀️ switch** (top right) changes between the dark theme (the default) and a
  light theme in the colors of the game's JINE chat: pink sky with clouds, blue
  bubbles for Ame, green for you. The choice is saved in that browser.
- **Reading:** one centered column like X's timeline (about 70 characters per
  line), 16px text with 1.5 line spacing. Dark uses Inter; light uses
  DotGothic16, a pixel font close to the JINE's. Both ship in `static/fonts`
  (SIL Open Font License), so nothing loads from the internet.
- **🖥️ Console** shows the server's live log: every AI call (purpose, model,
  time, tokens, cache), the turn's dice, memory updates and errors. The same
  lines go to `logs/server.log`, with API keys hidden.
- **🌐** changes the language. Before the first message, the opening scene
  switches with it.
- **Pins** are facts she always keeps in mind. **Recalibrate** folds the
  whole conversation window into memory and starts a fresh one (nothing is
  deleted), for when the chat has drifted. **Re-summarize** folds everything
  but the last few messages into memory now.
- **🎭 Sprites** opens the sprite manager (section 7).

DeepSeek's "thinking" mode is off by default because it makes replies much
slower. For even faster replies, pick `deepseek-v4-flash` as the model.

---

## 4. How a turn works

`prompting.build_messages()` builds the prompt cache-first. Every provider
here bills the part of a request that repeats the start of an earlier one at
a fraction of the normal price (on DeepSeek V4, about 1/50 to 1/120 of it;
on Grok, about 1/4 to 1/6 — check each provider's pricing page, it changes),
so the prompt is ordered from what never changes to what changes every turn:

1. The system prompt: `character.md`, the canon, the relationship stage
   (WARY → THAWING → OPEN → DEVOTED, from the number of turns or set by hand
   in Settings), the ongoing situation and your profile — then her
   **memory block**: the story so far, the latest chapter summaries,
   `us.md`, your pins and the files of the people being talked about. The
   first part changes almost never; the memory block only when old messages
   are folded into memory (section 5).
2. The **conversation window**, word for word. It starts at a fixed message
   and every turn only adds to its end, so all of it is served from cache.
3. A final user turn with this turn's `<context>` (mode, time apart, someone
   just named, relevant older moments from search), `<direction>` (a few
   short notes, like an author's note) and your message. Per-turn notes go here, last, because that's where
   the model follows them best and because some providers move every system
   message to the top of the prompt.

The reply then goes through `enforcers.py`:

- **Language and dialect.** A regex looks for words from another language,
  or voseo in a tuteo dialect; only if it finds some is the model asked to
  rewrite.
- **Line editor** (Settings → "Polish her lines", **off by default**: it's a
  second call to the main model on every reply, and it stays off until a
  before/after measurement shows it helps). The main
  model reads the reply as an editor and returns a few exact edits: spoken
  lines nobody would say out loud, narration that reads machine-written, a
  job title used as a name, too many lines starting with "You". When she
  talks too much it may cut one throwaway line (never on stream). Every edit
  is validated (single exact match, similar length, never the « » inner
  voice or the sprite tag), so a bad answer changes nothing.
- **Inner voice.** If the « » line is missing, a cheap call writes one for
  the scene; if there are several, one is kept.

Texture (sounds, swearing, whimpers, exclamations) comes from who she is in
`character.md`; nothing is inserted afterwards.

`sprites.py` then picks the sprite from the tag the model wrote, or from a
small classifier call if it wrote none, and everything is saved.

**Engine v2 — what the notes are for.** The code tells the model only what
it can't see for itself: the time since your last message, a burst of short
messages, the mode, her memory, and measured repetition (an opening she
keeps reusing, talking too much, his job creeping in). Reading your message
and reacting in character is the model's job, guided by `character.md`.
For variety, `dice.py` adds at most one random beat (4 turns in 10), the
way roleplay presets' "variety" toggles do. Earlier versions rolled about
15 dice and matched your words against a list of reactions; see
`AUDITORIA_MOTOR_2026-12-15.md` for why that was replaced, and how to
measure the change (`audit_reference_vs_db.py --from-id / --to-id`).

**KAngel.** Going live is decided in code. When your message starts the
stream ("she starts the stream", "goes live"…) or ends it ("ends the
stream"…), the prompt says so and the sprite is held to the matching family:
a tag from the wrong family is mapped to its counterpart
(ame_happy → kangel_happy).

---

## 5. Memory

| Layer | Where | What it holds | Who writes it | When the model sees it |
|---|---|---|---|---|
| **Core** | `character.md` | Who Ame is: personality, voice, rules | You | Always (cached) |
| **Canon** | `canon.md` | Her official past: game + anime eps 1–12 (ep 13 doesn't exist; P-chan is a hallucination shaped like the Pien plush) | You, once | All of it, cached, while it's under ~24,000 characters; past that, `## ALWAYS` every turn and each entry when that person is named |
| **Story so far** | `settings.story_so_far` | The whole relationship in under 2,000 characters, rewritten at every fold | The app, in the background | Always (memory block, cached) |
| **Her state** | `settings.her_state` | How she's doing inside right now (2-4 sentences); moves slowly, for better or worse, with what happens, including time apart | The app, at every fold | Always (memory block, cached) |
| **Summaries** | `summaries` table | One per folded stretch | The app, in the background | The latest two (memory block, cached) |
| **Living memory** | `memories/*.md` | What happens in this story: one file per person + `us.md` (Ame and you) | The app (you can correct it) | `us.md` always; people being talked about in the memory block; anyone else when named |
| **History** | `messages` table | Every message, with an embedding | The app | The conversation window word for word, plus semantic search |

**The conversation window and folding.** The window holds the conversation
word for word from a fixed starting message. When it reaches the size set by
the summary level (14, 20 or 28 messages for high, medium and low, or about
40,000 characters), one background call to the cheap model folds its oldest
messages into memory, keeping the last 8: it writes the summary of that
stretch, rewrites the story so far and updates the living-memory files (adds
a fact, replaces one that changed, removes one that's no longer true, or
creates a file for a new person), all in one reply. Then the window starts
after them. A message leaves the window only once memory has it, so nothing
falls in between. If a fold fails (no internet), the window just keeps
growing and the fold is tried after the next turn. A memory file that grows
too long condenses itself. To correct a memory, edit the file and save; the
app re-reads it.

This is the layout long-running companion and agent engines use: a fixed
system prompt, always-visible memory blocks, a message window whose evicted
messages are summarized recursively, and searchable history (MemGPT/Letta);
facts merged with add/replace/delete instead of piling up (Mem0); memory work
done in the background on a cheaper model (Letta's sleep-time agents); and
lore that stays active while it's being talked about (SillyTavern lorebooks).

**Search.** Every message gets an embedding from the local model so it can
be found by meaning. Long messages are also indexed in overlapping chunks.
Embeddings are computed in the background after you've seen the reply.

If the model refuses to fold a stretch, a neutral retry and then a minimal
summary are used, so memory never gets stuck. If its JSON comes back broken,
the summary and the story are recovered and only the file updates are
skipped that time.

**Moving a story to another PC:** copy `ame.db` and `memories/` together.

### Tools

Run these from the app folder with Ame stopped:

```
python seed_memory.py --from 1 --dry-run
```
Builds living memory from history that existed before it (for example an
`ame.db` from an older version). `--dry-run` only counts the calls it would
make.

```
python re_embed_all.py
```
Recomputes every embedding. Only needed if you change the embedding model in
`memory.py`.

---

## 6. Configuration

Everything is editable without touching Python:

- **`character.md`**: personality, voice, rules, sprite tags,
  relationship stages. Reloaded automatically when it changes.
- **`canon.md`**: her official past, entry by entry.
- **`config.md`**: the opening scene (one section per language: English,
  Spanish with tú, Rioplatense Spanish with vos, Italian, Japanese, Korean,
  Chinese; a language without its own section gets the English one) and the
  ongoing situation.
- **Settings (in the app)**: provider, model, API key, base URL, language,
  thinking/reasoning mode, summary frequency and more. Applied on your next
  message.

| Provider | Image support |
|---|---|
| Grok (xAI) | `grok-4.3-latest` only |
| Qwen (Alibaba) | `-vl-` models only (e.g. `qwen-vl-max`) |
| DeepSeek | No (text-only API) |
| GPT (OpenAI) | Yes |

Any provider can point to a custom OpenAI-compatible base URL (a gateway or
router) instead of its official endpoint.

---

## 7. Sprites

`/sprites` (🎭 Sprites in the chat, **SPRITES** in the launcher) lists every
emotion, Ame's and KAngel's, with its images, how many replies used it and
whether it's missing. From there you can replace an image, add variants
(one is picked at random), remove images (moved to `images/sprites/_trash/`)
and create new emotions. Custom emotions are stored in
`images/sprites/custom_tags.json` and their descriptions go into the prompt
so the model can use them. Files are checked by content (GIF, PNG, WebP,
JPEG, up to 15 MB).

`SPRITE_LIST.md` lists the 31 built-in emotions (20 for Ame, 11 for KAngel)
and the file names, for adding images by hand.

---

## 8. API

Plain JSON over HTTP (interactive docs at `/docs` while the server runs).

| Endpoint | Method | Purpose |
|---|---|---|
| `/chat_stream` | POST | Send a message; the reply streams as server-sent events |
| `/chat` | POST | Send a message; the whole reply at once |
| `/continue` | POST | Extend Ame's last reply (once) |
| `/regenerate_stream` | POST | Write a new version of the last reply |
| `/select_version` | POST | Show another version of the last reply |
| `/opening` | GET | The opening scene, on a new chat |
| `/history` | GET | Past messages |
| `/upload_image` | POST | Attach an image to your next message (20 MB max) |
| `/pins`, `/pins/{id}` | GET / POST / PUT / DELETE | Pinned notes |
| `/summaries` | GET | Summaries |
| `/recalibrate` | POST | Stop sending the recent conversation word for word |
| `/resummarize` | POST | Run a summary pass now |
| `/profile` | GET / POST | Your profile |
| `/onboarding_status`, `/onboarding` | GET / POST | Welcome wizard |
| `/settings` | GET / POST | Settings, applied immediately |
| `/console` | GET | Live server log |
| `/cache_stats` | GET | Prompt-cache stats of the last call |
| `/sprite_status` | GET | Which sprite images are present or missing |
| `/sprites_api/*` | GET / POST | Sprite manager: catalog, upload, delete, emotions |

---

## 9. Project layout

```
ame_launcher.py         Launcher and installer window (Tkinter)
installer_i18n.py       Launcher texts (English, Spanish, Italian)
install.py              Installs the dependencies; also works from the console
start.sh / start.bat    Open the launcher
main.py                 FastAPI app: every HTTP endpoint and the turn pipeline
prompting.py            Builds the prompt each turn; relationship stage
enforcers.py            Post-processing: language, line editor, inner voice,
                        repetition check
dice.py                 One optional random beat per turn
sprites.py              Sprite library, tags and fallback classification
memory.py               Embeddings, chunked search
consolidator.py         The conversation window; folding old messages into
                        memory (summary, story so far, living memory)
canon.py                Canon (canon.md): cached whole, or by name if it grows
living_memory.py        Per-person living memory (memories/)
database.py             All SQLite access
llm.py                  Calls to the providers, with retries and clear errors
app_config.py           Loads config.md and character.md; constants
remote_access.py        Access key for other devices
console_log.py          The in-app console
qrcodegen.py            QR encoder (Project Nayuki, MIT)
character.md            Who Ame is
canon.md                Her official past
config.md               Opening scene and ongoing situation
static/                 The chat page and the sprite manager
images/                 Avatars and sprites
memories/               Living memory files (created by the app)
seed_memory.py, re_embed_all.py, migrate_summaries.py, check_embeddings.py,
audit_reference_vs_db.py, clean_suffix.py
                        Maintenance scripts, run from this folder (section 5)
tests/                  Tests (run_tests.bat / run_tests.sh)
logs/                   install.log, server.log
ame.db                  Your data, created on first run
```

---

## 10. Data and privacy

Everything lives on your computer: `ame.db` and `memories/`. Nothing is sent
anywhere except your messages to the provider you configured, with your own
key. No analytics, no accounts, no sync.

To back up, copy `ame.db` and `memories/`. To start over, delete both; they
are recreated empty on the next start.

## Credit and legal

Made by Kerveros ([@KerverosJim](https://x.com/KerverosJim)). Unofficial,
non-commercial fan work and parody; see `LEGAL.md` (also **LEGAL** in the
launcher) for the disclaimer.
