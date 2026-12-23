"""
consolidator.py — the conversation window and the folding of old messages
into memory.

Why it exists (cost). Every provider here caches prompts by PREFIX: the part
of a request that is byte-identical to the start of an earlier request is
billed at the cached rate (a tenth to a fiftieth of the normal input price,
depending on the provider). A sliding "last 12 messages" buffer changes its
first message on every turn, so only the system prompt was ever cached and
the whole conversation was billed fresh, turn after turn. Here the window
starts at a fixed message and turns only ADD to its end, so everything up
to the new turn is served from cache. The cache breaks once per fold (every
few turns), not on every turn.

Why it exists (memory). Before, messages left the literal buffer on a
sliding count while summaries were written on a separate schedule, so a
stretch of recent conversation could be in neither. Here a message leaves
the window only once it has been folded into memory.

The design follows the usual industrial pattern for long-running companions:

  · MemGPT / Letta: a fixed system prompt, then "core memory" blocks that
    are always in context, then the message window; messages evicted from
    the window are summarized recursively ("story so far"), and the full
    history stays searchable (memory.semantic_search = recall memory).
  · Mem0: facts are extracted from the evicted messages and merged into
    the existing ones with add / replace / delete operations, instead of
    piling up (living_memory.apply_operations).
  · Letta's sleep-time agents: this bookkeeping runs in the background on
    a cheaper model, never in the user's critical path.
  · SillyTavern lorebooks: the files of people who are being talked about
    stay "sticky" in the cached block; anyone else is added to the turn
    only when named.

One fold = ONE call to the cheap model, which returns the summary of the
stretch, the updated story so far and the living-memory operations
together (before, a summary with the main model and a separate
living-memory pass read the same messages twice).

The prompt, in order (prompting.build_messages):
  1. system: character.md + canon + stage + situation + profile   (cached; changes almost never)
             + the memory block below                             (cached; changes once per fold)
  2. the window, word for word                                    (cached up to the new turn)
  3. this turn: <context>, <direction>, the message               (new every turn)
"""

import json
import re
import threading
import time

import canon
import database as db
from app_config import aux_model
import living_memory
import memory
from app_config import (
    LANGUAGE_LABELS,
    RECENT_MSG_CHAR_CAP,
    SUMMARY_LEVEL_TO_INTERVAL,
    WINDOW_CHAR_LIMIT,
    WINDOW_HARD_CAP,
    WINDOW_KEEP,
)
from llm import TruncatedReply, call_llm

CHUNK_INPUT_CAP = 24000     # characters of messages per fold call
STORY_CAP = 2600            # characters of "story so far" kept
STORY_TARGET = 2000         # what the fold is asked for (the cap leaves slack)
STATE_CAP = 900             # characters of "her state" kept
GAP_SECONDS = 20 * 3600     # a pause this long counts as time apart
RECENT_CHAPTERS = 2         # latest stretch summaries in the memory block
MAX_ROUNDS = 8              # folds per run (a long backlog is caught up in rounds)
CONV_ID = "ame-app-consolidate"

_lock = threading.Lock()


# ────────────────────────────────────────────────────────────────
# The window
# ────────────────────────────────────────────────────────────────

def init() -> None:
    """At startup. On an install from before this engine, the window starts
    where the old summaries (or a Recalibrate) left off, so nothing that
    wasn't summarized drops out; the backlog is folded in the background."""
    living_memory.init()
    if db.get_window_start() >= 0:
        return
    s = db.get_settings()
    reset = int(s.get("buffer_reset_id") or 0)
    # The last WINDOW_KEEP messages stay word for word even if a summary
    # already covers them (the old buffer was sending them too).
    start = max(reset, min(db.last_summary_end(), db.max_message_id() - WINDOW_KEEP))
    db.set_window_start(max(start, 0))
    print(f"[window] set up: the conversation window starts after message {start}")


def _days(seconds: float) -> str:
    d = round(seconds / 86400)
    return "about a day" if d <= 1 else f"{d} days"


def time_apart_note(user_label: str) -> str | None:
    """One plain line when he comes back after a long silence (time apart is
    something she feels; the model can't know it from the messages)."""
    last = db.last_message_ts()
    if not last or time.time() - last < GAP_SECONDS:
        return None
    return (f"Time: it's been {_days(time.time() - last)} since she last heard "
            f"from {user_label}.")


def window_rows() -> list:
    return db.get_window_rows(max(db.get_window_start(), 0))


def _cap(content: str) -> str:
    if len(content) <= RECENT_MSG_CHAR_CAP:
        return content
    return (content[:RECENT_MSG_CHAR_CAP]
            + "\n[... long message truncated here to save context; "
              "the full text is preserved in memory and summaries ...]")


def window_messages(rows: list) -> list[dict]:
    """The window as chat messages. Each message is capped the same way
    every turn (so it stays byte-identical); if folding has been failing and
    the window grew past WINDOW_HARD_CAP, the oldest messages are left out
    of the prompt (they stay in the database and in search)."""
    msgs = [{"role": r["role"], "content": _cap(r["content"])} for r in rows]
    total = sum(len(m["content"]) for m in msgs)
    dropped = 0
    while len(msgs) > 2 and total > WINDOW_HARD_CAP:
        total -= len(msgs[0]["content"])
        msgs.pop(0)
        dropped += 1
    if dropped:
        print(f"[window] {dropped} old message(s) left out of the prompt: the window "
              "is over its hard cap because folding hasn't caught up yet")
    return msgs


def _limit(level: str) -> int | None:
    return SUMMARY_LEVEL_TO_INTERVAL.get(level, SUMMARY_LEVEL_TO_INTERVAL["medium"])


def keep_count(rows: list, keep: int = WINDOW_KEEP) -> int:
    """How many of the newest messages stay word for word after a fold: up
    to `keep`, but no more than half the size limit, so a session of long
    messages doesn't sit right under the limit and fold on every turn."""
    n, total = 0, 0
    for r in reversed(rows):
        if n >= keep or (n >= 2 and total + len(r["content"]) > WINDOW_CHAR_LIMIT // 2):
            break
        n += 1
        total += len(r["content"])
    return n


def is_due(rows: list, level: str) -> bool:
    limit = _limit(level)
    if limit is None or len(rows) <= keep_count(rows):
        return False
    size = sum(len(r["content"]) for r in rows)
    return len(rows) >= limit or size >= WINDOW_CHAR_LIMIT


# ────────────────────────────────────────────────────────────────
# The memory block (core memory, cached until the next fold)
# ────────────────────────────────────────────────────────────────

def memory_block(rows: list, user_label: str) -> tuple[str, frozenset]:
    """The memory that travels in the cached system prompt, and the slugs of
    the people's files it already includes. Everything in it changes only
    when a fold happens (or when you edit pins or memory files), so it stays
    byte-identical between folds."""
    story = db.get_story_so_far().strip()
    chapters = db.get_recent_summaries(RECENT_CHAPTERS)
    pins = db.get_pin_contents()

    # People named in the latest chapters or at the start of the window: a
    # fixed set for this stretch (the first WINDOW_KEEP messages don't change).
    anchor = chapters + [r["content"] for r in rows[:WINDOW_KEEP]]
    sticky, used = [], 0
    for e in living_memory.mentioned_in(anchor):
        size = sum(len(f) for f in e["facts"])
        if used + size > living_memory.STICKY_BUDGET and sticky:
            break
        sticky.append(e)
        used += size

    state = db.get_her_state().strip()
    parts = []
    if story or chapters:
        parts.append(
            f"═══ MEMORY — her story with {user_label} so far (it all really "
            "happened; when it matters, use a concrete detail from here, not a "
            "vague \"I remember\") ═══")
        if story:
            parts.append("The story so far:\n" + story)
        if chapters:
            parts.append("Most recently, just before the conversation below:\n"
                         + "\n".join(f"- {c}" for c in chapters))
    if state:
        parts.append("How she is doing inside right now (it colors her mood, energy and "
                     "what surfaces; it changes slowly, for better or worse, with what "
                     "happens):\n" + state)
    us = living_memory.always_block().strip()
    if us:
        parts.append(us)
    if pins:
        parts.append("Pinned facts (always true):\n" + "\n".join(f"- {p}" for p in pins))
    people = living_memory.render_entries(sticky).strip()
    if people:
        parts.append(people)
    text = ("\n\n" + "\n\n".join(parts) + "\n") if parts else ""
    return text, frozenset(e["slug"] for e in sticky)


# ────────────────────────────────────────────────────────────────
# Folding (background, cheap model)
# ────────────────────────────────────────────────────────────────

# Static on purpose (no names, no language): byte-identical on every call, so
# providers cache it. The per-call details go in the user message.
_SYSTEM = """You are the memory engine of a roleplay companion app. The character is Ame (from NEEDY GIRL OVERDOSE); the user is the person she lives with — their name is given below. Some messages are about to leave the conversation window, so later turns will only know them through what you write now.

Return ONLY one JSON object, with exactly these four keys:
{"summary": "...", "story_so_far": "...", "her_state": "...", "operations": [...]}

"summary": 3-6 plain sentences, third person, about the NEW MESSAGES only: what happened and where, what the user told her about themselves, promises and plans, names, objects and phrases that became meaningful, running jokes, and how the relationship shifted. Only what is in the text; nothing invented.

"story_so_far": the STORY SO FAR rewritten so it now also covers the new messages, in under 2000 characters (the limit is given next to it). It is the long memory of the whole relationship: keep the threads that still matter (how they met, turning points, promises, open threads, important people), compress older details harder than recent ones, and drop what no longer matters. Never drop a promise or an open thread that is still open.

"her_state": HER STATE rewritten after the new messages: 2-4 sentences, present tense, on how Ame is doing inside right now — her baseline mood and energy, what is weighing on her or lifting her, how close the old patterns are (the internet, the need to be watched, the urge to hurt herself, the collapse), and whether she is getting better, worse or holding. Base it only on what happened: how he treats her, time apart, fights and repairs, good ordinary days, her past being touched, the internet. Mental health moves slowly and both ways, like in a real person: one bad moment dents it, a pattern moves it; real care over time heals, neglect and hurt open old wounds, sometimes all the way down. Describe what she feels and what pulls at her, never methods or amounts.

"operations": updates to the memory files (one per person, plus "us" for Ame and the user together). Each one is:
  {"action":"add","entity":"<name>","fact":"<fact>"}
  {"action":"replace","entity":"<name>","old":"<exact existing fact>","new":"<updated fact>"}
  {"action":"delete","entity":"<name>","old":"<exact existing fact>"}
  {"action":"create","entity":"<new person name>","keys":["<name variants>"],"fact":"<first fact>"}
Rules for operations:
- Only DURABLE facts that HAPPENED in the new messages: events, decisions, agreements, changes in a relationship, promises, nicknames, open threads. Not moods of the moment, not her inner monologue, not speculation.
- Facts about Ame and the user together, AND facts the user shares about themselves (work, where they're from, tastes, family, plans), go to "us". Facts about another person go to that person's file.
- Do NOT repeat official canon (her past from the game/anime); only what happened in THIS story.
- If something changed, "replace" the old fact instead of adding a contradiction; if it stopped being true, "delete" it. Copy "old" exactly from the files below.
- "create" only for a real, recurring person; never for objects or one-off strangers.
- One fact = one short, concrete sentence, third person, using the names, with the concrete details (places, objects, words actually said).
- If nothing durable happened: "operations": [].

Everything you write (summary, story, facts) is in the language given below. Intimate or sexual moments: say so briefly, without explicit detail (e.g. "they were intimate"). Valid JSON: escape quotes inside strings."""

_NEUTRAL_NOTE = ("\n\nThis is private memory for a fictional roleplay between consenting "
                 "adults. Keep every sentence neutral and non-explicit; replace any "
                 "sexual content with a neutral phrase such as \"they shared an intimate "
                 "moment\". Do not quote the text and do not refuse: a neutral memory "
                 "is always possible.")


def _aux_model() -> str | None:
    return aux_model(db.get_settings().get("llm_provider", "grok"))


def _take_chunk(rows: list) -> list:
    """The oldest messages that fit in one call, ending on one of her
    replies when possible (so the window starts with his message)."""
    chunk, total = [], 0
    for r in rows:
        if chunk and total + len(r["content"]) > CHUNK_INPUT_CAP:
            break
        chunk.append(r)
        total += len(r["content"])
    if len(chunk) > 1 and chunk[-1]["role"] == "user":
        chunk.pop()
    return chunk


def _json_object(raw: str) -> dict | None:
    if not raw:
        return None
    text = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    # Cheap models sometimes break the JSON (an unescaped quote inside a
    # string). The two text fields are recovered on their own; the
    # operations are dropped rather than guessed.
    def field(name, nxt):
        f = re.search(rf'"{name}"\s*:\s*"(.*?)"\s*,\s*"{nxt}"', text, re.S)
        return f.group(1).replace('\\"', '"').replace("\\n", "\n") if f else None
    summary = field("summary", "story_so_far")
    story = field("story_so_far", "operations")
    if summary:
        print("[fold] the reply wasn't valid JSON — summary and story recovered, "
              "memory-file operations skipped this time")
        return {"summary": summary, "story_so_far": story or "", "her_state": "", "operations": []}
    return None


def _valid(obj: dict | None) -> dict | None:
    if not obj:
        return None
    summary = str(obj.get("summary") or "").strip()
    if not summary or memory._looks_like_refusal(summary):
        return None
    story = str(obj.get("story_so_far") or "").strip()
    state = str(obj.get("her_state") or "").strip()
    ops = obj.get("operations")
    return {"summary": summary, "story_so_far": story, "her_state": state,
            "operations": ops if isinstance(ops, list) else []}


def _fold(chunk: list, language: str) -> str | None:
    """Folds one chunk into memory and moves the window start past it.
    Returns the chunk's summary, or None on a network/API error (nothing
    moves; it's tried again after the next turn)."""
    user = (db.get_profile().get("user_name") or "").strip() or "the user"
    lang = LANGUAGE_LABELS.get(language, language)
    speaker = {"user": user, "assistant": "Ame"}
    lines, prev_ts = [], db.ts_before(chunk[0]["id"])
    for r in chunk:
        ts = r["ts"] if "ts" in r.keys() else None
        if prev_ts and ts and ts - prev_ts >= GAP_SECONDS:
            lines.append(f"[… {_days(ts - prev_ts)} without a word between them …]")
        prev_ts = ts or prev_ts
        lines.append(f"[{r['id']}] {speaker.get(r['role'], r['role'])}: {r['content']}")
    messages_text = "\n\n".join(lines)
    story = db.get_story_so_far().strip()
    if not story:
        # An install from before this engine: its summaries seed the story.
        older = db.get_recent_summaries(8)
        if older:
            story = "(Earlier summaries, to be merged into a story:)\n" + "\n".join(older)[-6000:]

    files = living_memory.entries()
    normalized = canon._norm(messages_text)
    relevant = [e for s, e in sorted(files.items())
                if s == living_memory.ALWAYS_ENTRY or e["pattern"].search(normalized)]
    state = db.get_her_state().strip()
    prompt = (f"Language for everything you write: {lang}\n"
              f"The user's name: {user}\n\n"
              f"STORY SO FAR ({len(story)} characters; your rewrite must stay under "
              f"{STORY_TARGET}: make room by compressing the oldest parts):\n"
              f"{story or '(nothing yet: this is the beginning)'}\n\n"
              f"HER STATE:\n{state or '(not written yet: start from the character as she is at the beginning: recovered, stable, fragile underneath)'}\n\n"
              "EXISTING FILES: " + (", ".join(e["name"] for e in files.values()) or "(none)")
              + "\n\nCURRENT RELEVANT FILES:\n"
              + ("\n\n".join(f"### {e['name']}\n" + "\n".join(f"- {f}" for f in e["facts"])
                             for e in relevant) or "(none)")
              + "\n\nNEW MESSAGES:\n" + messages_text)

    print(f"[fold] folding messages {chunk[0]['id']}–{chunk[-1]['id']} into memory "
          f"({len(chunk)} messages, {len(relevant)} memory files)…")
    result = None
    for system in (_SYSTEM, _SYSTEM + _NEUTRAL_NOTE):
        try:
            raw = call_llm([{"role": "system", "content": system},
                            {"role": "user", "content": prompt}],
                           # Folds used up to ~2350 of 2500: a cut reply loses
                           # its operations (they come last in the JSON).
                           max_tokens=5000, temperature=0.2, conv_id=CONV_ID,
                           model=_aux_model(), reasoning=None, strict=True)
        except TruncatedReply:
            print("[fold] the reply was cut off — will try again after the next turn")
            return None
        except Exception as e:
            print(f"[fold] failed, will try again after the next turn "
                  f"(the messages stay in the window): {e}")
            return None
        result = _valid(_json_object(raw))
        if result:
            break
        print(f"[fold] refusal or unreadable reply ({(raw or '').strip()[:80]!r})"
              + (" — retrying with a neutral framing" if system == _SYSTEM else ""))
    if result is None:
        # Two refusals: a minimal summary without AI, so memory never gets stuck.
        fam = "es" if language.startswith("es") else (language if language in memory._SUMMARY_FALLBACK else "en")
        result = {"summary": memory._SUMMARY_FALLBACK[fam].format(
                      a=chunk[0]["id"], b=chunk[-1]["id"], user=user),
                  "story_so_far": "", "her_state": "", "operations": []}

    log = living_memory.apply_operations(result["operations"])
    for line in log:
        print("[living-memory] " + line)
    new_story = _fit_story(result["story_so_far"] or db.get_story_so_far(), language)
    db.save_summary(chunk[0]["id"], chunk[-1]["id"], result["summary"])
    db.set_story_so_far(new_story)
    if result.get("her_state"):
        db.set_her_state(_sentences_under(result["her_state"], STATE_CAP))
        print(f"[fold] her state now: {result['her_state'][:160]}")
    db.set_window_start(chunk[-1]["id"])
    living_memory._condense_if_needed(language)
    print(f"[fold] done: summary {len(result['summary'])} chars, story "
          f"{len(new_story)} chars, {len(log)} memory change(s); the window now "
          f"starts after message {chunk[-1]['id']}")
    return result["summary"]


_SHORTEN = """You shorten the long-term story of a relationship between a user and Ame, a character in an ongoing story. Rewrite it in under {target} characters, in {lang}. Keep: how they met, every turning point (what they are to each other now), promises and open threads, important people. Compress the oldest parts hardest and keep the most recent events clear. Intimate moments: say so briefly, without detail. Reply with the story only."""


def _sentences_under(text: str, cap: int) -> str:
    """Whole sentences up to cap (never half a sentence)."""
    text = (text or "").strip()
    if len(text) <= cap:
        return text
    cut = text[:cap]
    end = max(cut.rfind(p) for p in ".!?。！？")
    return cut[:end + 1] if end > 0 else cut


def _keep_newest(story: str) -> str:
    """Last resort without AI: the first sentence (how it began) plus the
    newest sentences that fit. The old code kept the beginning and cut the
    end, so the newest events never got in and the story froze."""
    sentences = re.split(r"(?<=[.!?。！？])\s+", story.strip())
    head = sentences[0][:400]
    tail, size = [], len(head) + 3
    for s in reversed(sentences[1:]):
        if size + len(s) + 1 > STORY_CAP:
            break
        tail.insert(0, s)
        size += len(s) + 1
    return (head + " … " + " ".join(tail)).strip()


def _shorten(text: str, language: str, source: str = "story") -> str | None:
    lang = LANGUAGE_LABELS.get(language, language)
    try:
        out = call_llm([{"role": "system", "content": _SHORTEN.format(target=STORY_TARGET, lang=lang)},
                        {"role": "user", "content": text}],
                       max_tokens=2000, temperature=0.2, conv_id=CONV_ID,
                       model=_aux_model(), reasoning=None, strict=True)
    except Exception as e:
        print(f"[story] couldn't shorten the {source}: {e}")
        return None
    out = (out or "").strip().strip('"').strip()
    return out if 200 <= len(out) <= STORY_CAP else None


def _fit_story(story: str, language: str) -> str:
    """The story under its cap without losing what just happened: the cheap
    model shortens it, and if that fails the oldest sentences go."""
    story = (story or "").strip()
    if len(story) <= STORY_CAP:
        return story
    short = _shorten(story, language)
    if short:
        print(f"[story] {len(story)} → {len(short)} chars (shortened)")
        return short
    kept = _keep_newest(story)
    print(f"[story] {len(story)} → {len(kept)} chars (kept the newest part)")
    return kept


def repair_memory() -> bool:
    """Once per install, in the background at startup: the story and the
    always-on memory file are rebuilt from every chapter summary (installs
    from before the caps stopped cutting the newest events). Retried at the
    next start if offline."""
    if db.get_story_rev() >= 2:
        return True
    ok = repair_story()
    if ok:
        language = db.get_settings().get("language", "en")
        with _lock:
            ok = living_memory.repair_from_chapters(db.get_all_summaries(), language)
    if ok:
        db.set_story_rev(2)
    return ok


def repair_story() -> bool:
    """Once per install: rebuild the story from every chapter summary.
    Before this fix a story over its cap had its end cut at every fold, so
    it froze and the newest chapters (a relationship change, say) never got
    in. Runs in the background at startup; retried next start if offline."""
    if db.get_story_rev() >= 1:
        return True
    chapters = db.get_all_summaries()
    if not chapters:
        db.set_story_rev(1)
        return True
    language = db.get_settings().get("language", "en")
    text = "\n\n".join(f"Chapter {i}: {c}" for i, c in enumerate(chapters, 1))
    if len(text) > CHUNK_INPUT_CAP:                 # keep the newest chapters whole
        text = text[-CHUNK_INPUT_CAP:]
    with _lock:
        story = _shorten(text, language, source="chapters")
        if not story:
            return False
        db.set_story_so_far(story)
        db.set_story_rev(1)
    print(f"[story] rebuilt from {len(chapters)} chapters: {len(story)} chars")
    return True


def consolidate(force: bool = False, keep: int = WINDOW_KEEP, wait: bool = False) -> str | None:
    """Folds the oldest messages of the window into memory when the window
    reached its limit (or always, with force), keeping the last `keep`
    messages. Safe to call after every turn: it returns at once when there's
    nothing to do or another fold is already running. Returns the summaries
    written, or None."""
    if not (_lock.acquire(timeout=120) if wait else _lock.acquire(blocking=False)):
        return None
    try:
        settings = db.get_settings()
        level = settings.get("summary_level", "medium")
        language = settings.get("language", "en")
        written = []
        for _ in range(MAX_ROUNDS):
            rows = window_rows()
            n_keep = keep_count(rows, keep)
            if len(rows) <= n_keep or not (force or is_due(rows, level)):
                break
            chunk = _take_chunk(rows[:len(rows) - n_keep])
            if not chunk:
                break
            summary = _fold(chunk, language)
            if summary is None:
                break
            written.append(summary)
            if not force and not is_due(window_rows(), level):
                break
        return "\n\n".join(written) or None
    finally:
        _lock.release()


def recalibrate() -> dict:
    """Folds the whole window into memory and starts a fresh one after the
    last message. Nothing is deleted."""
    pending = len(window_rows())
    summary = consolidate(force=True, keep=0, wait=True)
    result = db.recalibrate_buffer()
    result["cleared"] = pending
    return {"summarized": summary is not None, **result}


def overview() -> dict:
    """For the memory panel: the window and what the next fold needs."""
    settings = db.get_settings()
    rows = window_rows()
    return {"window": len(rows), "limit": _limit(settings.get("summary_level", "medium")),
            "story_so_far": db.get_story_so_far(), "her_state": db.get_her_state()}
