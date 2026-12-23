"""
living_memory.py — Ame's living memory: what happens in this story, per person.

Three layers, each with a different owner:
  · character.md  → who Ame is (you edit it).
  · canon.md      → her official past: game + anime eps 1–12. Fixed.
  · memories/     → what happened AFTERWARDS, in the app. One file per person
                    (michica.md, kache.md, us.md…). The app writes them on its
                    own; you can read and correct them as plain text.

How it grows (memories that get updated, not a history that is re-read in
full — the Mem0 pattern):
  1. When old messages leave the conversation window, consolidator.py reads
     them in ONE call to the cheap model, together with the files of the
     people who appear in them, and gets back the operations for these
     files along with the summary of that stretch.
  2. Operations: add a fact, replace one that changed, delete one that is
     no longer true, or create a file for a new person. They are applied
     here, with validation. The canon is never touched: a fact that is
     already canon is not repeated here.
  3. A file longer than ENTRY_CAP characters is condensed (keeping the
     concrete facts).
  consolidate() below is the older, facts-only pass. The app no longer runs
  it on its own; seed_memory.py uses it to build memory from history
  that existed before living memory.

How it is used (consolidator.py places it):
  · us.md (the relationship between Ame and the user) is always included,
    in the memory block that is cached until the window moves.
  · The files of people named around the start of the window go in that
    same cached block; anyone else is added to the turn only when named.

Compatibility with installs from before the English rename: the old folder
memoria/ is moved to memories/, nosotros.md becomes us.md, and files or
model replies using the Spanish keywords are still understood.
"""

import json
import os
import re
import threading
import time

import canon
import database as db
from app_config import aux_model
from app_config import BASE_DIR, LANGUAGE_LABELS
from llm import call_llm

MEMORY_DIR = os.path.join(BASE_DIR, "memories")
STATE_PATH = os.path.join(MEMORY_DIR, ".state.json")
ALWAYS_ENTRY = "us"               # memories/us.md
CONSOLIDATE_EVERY = 8             # seed tool: new messages before consolidating
ENTRY_CAP = 3500                  # characters; above this a file is condensed
INPUT_CAP = 24000                 # characters of messages per consolidation
TURN_BUDGET = 6000                # characters of living-memory files per turn
STICKY_BUDGET = 6000              # characters of people's files in the cached block

_OLD_DIR = os.path.join(BASE_DIR, "memoria")
_OLD_ALWAYS = "nosotros"
_KEY_PREFIXES = ("keys:", "claves:")
_US_NAMES = ("us", "nosotros", "ame and him", "ame and the user", "ame y el", "relationship", "relacion")

# Operation names and fields: English first, Spanish accepted for old replies.
_ACTIONS = {"add": "add", "agregar": "add", "replace": "replace", "reemplazar": "replace",
            "delete": "delete", "borrar": "delete", "create": "create", "crear": "create"}

_lock = threading.Lock()            # one consolidation at a time
_cache = {"signature": None, "entries": {}}


def _migrate_old_layout():
    """memoria/ → memories/, nosotros.md → us.md, .estado.json → .state.json."""
    try:
        if os.path.isdir(_OLD_DIR) and not os.path.exists(MEMORY_DIR):
            os.replace(_OLD_DIR, MEMORY_DIR)
        old_us = os.path.join(MEMORY_DIR, _OLD_ALWAYS + ".md")
        new_us = os.path.join(MEMORY_DIR, ALWAYS_ENTRY + ".md")
        if os.path.exists(old_us) and not os.path.exists(new_us):
            os.replace(old_us, new_us)
        old_state = os.path.join(MEMORY_DIR, ".estado.json")
        if os.path.exists(old_state) and not os.path.exists(STATE_PATH):
            with open(old_state, encoding="utf-8") as f:
                state = json.load(f)
            if "ultimo_id" in state:
                state["cursor_id"] = state.pop("ultimo_id")
            _save_state(state)
            os.remove(old_state)
    except (OSError, ValueError) as e:
        print(f"[living-memory] couldn't migrate the old memory folder: {e}")


# ── Files ──────────────────────────────────────────────────────────────────

def _slug(name: str) -> str:
    s = canon._norm(name)
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_") or "unnamed"


def _entry_path(slug: str) -> str:
    return os.path.join(MEMORY_DIR, slug + ".md")


def _read_entry(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    name, keys, facts = None, [], []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("# ") and name is None:
            name = line[2:].strip()
        elif line.lower().startswith(_KEY_PREFIXES):
            keys = [k.strip() for k in line.split(":", 1)[1].split(",") if k.strip()]
        elif line.startswith("- "):
            facts.append(line[2:].strip())
    if not name:
        return None
    slug = os.path.splitext(os.path.basename(path))[0]
    return {"slug": slug, "name": name, "keys": keys, "facts": facts,
            "pattern": canon.pattern_for([name] + keys)}


def _write_entry(entry: dict):
    """Atomic write: a power cut never leaves a half-written file."""
    os.makedirs(MEMORY_DIR, exist_ok=True)
    content = (f"# {entry['name']}\n"
               f"keys: {', '.join(entry['keys'])}\n"
               "<!-- Living memory: the app updates it on its own. You can correct it. -->\n\n"
               + "".join(f"- {fact}\n" for fact in entry["facts"]))
    tmp = _entry_path(entry["slug"]) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.replace(tmp, _entry_path(entry["slug"]))


def entries() -> dict:
    """{slug: entry}. Re-read only when some file changed (yours or the app's)."""
    try:
        names = sorted(n for n in os.listdir(MEMORY_DIR) if n.endswith(".md"))
        signature = tuple((n, os.path.getmtime(os.path.join(MEMORY_DIR, n))) for n in names)
    except OSError:
        return {}
    if signature != _cache["signature"]:
        fresh = {}
        for n in names:
            entry = _read_entry(os.path.join(MEMORY_DIR, n))
            if entry:
                fresh[entry["slug"]] = entry
        _cache.update(signature=signature, entries=fresh)
    return _cache["entries"]


# ── Use in the prompt ──────────────────────────────────────────────────────

def _facts_text(entry: dict) -> str:
    return "\n".join(f"- {fact}" for fact in entry["facts"])


def always_block() -> str:
    entry = entries().get(ALWAYS_ENTRY)
    if not entry or not entry["facts"]:
        return ""
    return ("\n═══ YOUR STORY WITH THEM (living memory: what has already happened between you) ═══\n"
            + _facts_text(entry) + "\n")


def active_entries(current_message: str, recent: list[str]) -> list[dict]:
    candidates = [e for s, e in entries().items() if s != ALWAYS_ENTRY and e["facts"]]
    now = canon._norm(current_message or "")
    context = canon._norm("\n".join(recent[-canon.CONTEXT_MESSAGES:]))
    chosen = [e for e in candidates if e["pattern"].search(now)]
    chosen += [e for e in candidates if e not in chosen and e["pattern"].search(context)]
    result, used = [], 0
    for e in chosen:
        size = len(_facts_text(e))
        if used + size > TURN_BUDGET and result:
            break
        result.append(e)
        used += size
    return result


def mentioned_in(texts: list[str]) -> list[dict]:
    """Files (other than us.md) whose person is named anywhere in `texts`,
    in a stable order (by file name)."""
    joined = canon._norm("\n".join(texts))
    return [e for s, e in sorted(entries().items())
            if s != ALWAYS_ENTRY and e["facts"] and e["pattern"].search(joined)]


def render_entries(active: list[dict]) -> str:
    if not active:
        return ""
    return ("\n═══ WHAT HAS HAPPENED WITH THEM IN THIS STORY (living memory: newer than "
            "the canon; if something changed, this wins) ═══\n"
            + "\n\n".join(f"【{e['name']}】\n{_facts_text(e)}" for e in active) + "\n")


def entries_block(current_message: str, recent: list[str],
                  exclude: set[str] | frozenset = frozenset()) -> str:
    """Files of the people named in this turn, minus `exclude` (the slugs
    already in the cached memory block)."""
    active = [e for e in active_entries(current_message, recent) if e["slug"] not in exclude]
    if not active:
        return ""
    print("[living-memory] entries this turn: " + ", ".join(e["name"] for e in active))
    return render_entries(active)


# ── Consolidation (background) ─────────────────────────────────────────────

def _read_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_state(state: dict):
    os.makedirs(MEMORY_DIR, exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def _messages_since(cursor_id: int) -> list:
    with db.db_ctx() as conn:
        return conn.execute(
            "SELECT id, role, content FROM messages WHERE id > ? ORDER BY id ASC",
            (cursor_id,)).fetchall()


def _max_id() -> int:
    with db.db_ctx() as conn:
        return conn.execute("SELECT COALESCE(MAX(id), 0) m FROM messages").fetchone()["m"]


_SYSTEM_PROMPT = """You are the memory system of a roleplay companion app. The character is Ame (from NEEDY GIRL OVERDOSE); {user} is the person she lives with (the user).
You maintain one memory file per person, plus "us" (Ame, {user} and their relationship). These files are what Ame will "remember" in future conversations, so keep what a close friend would remember.

You receive: (1) the current memory files that may be affected, (2) the names of all existing files, (3) the NEW conversation messages.
Return ONLY a JSON object: {"operations": [...]}. Each operation is one of:
  {"action":"add","entity":"<name>","fact":"<fact>"}
  {"action":"replace","entity":"<name>","old":"<exact existing fact>","new":"<updated fact>"}
  {"action":"delete","entity":"<name>","old":"<exact existing fact>"}
  {"action":"create","entity":"<new person name>","keys":["<name variants>"],"fact":"<first fact>"}

Rules:
- Only DURABLE facts that HAPPENED in these messages: events, decisions, agreements, changes in a relationship, promises, nicknames, open threads. Not moods of the moment, not her inner monologue, not speculation.
- Facts about Ame and {user} together, AND facts {user} shares about themselves (work, where they're from, tastes, family, plans), go to "us". Facts about another person (and what happened between that person and Ame or {user}) go to that person's file.
- Do NOT repeat official canon (her past from the game/anime); only what happened in THIS story.
- If something changed, use "replace" on the old fact instead of adding a contradiction. If something stopped being true, "delete" it.
- "create" only for a real, recurring person; never for objects or one-off strangers.
- One fact = one short, concrete sentence in {lang}, third person, using the names (Ame, {user}), with the concrete details (places, objects, words actually said). Intimate or sexual moments: mention them only briefly and without explicit detail.
- If nothing durable happened, return {"operations": []}."""


def _user_name() -> str:
    return (db.get_profile().get("user_name") or "").strip() or "the user"


def _call(user_prompt: str, language: str) -> str:
    settings = db.get_settings()
    model = aux_model(settings.get("llm_provider", "grok"))
    prompt = (_SYSTEM_PROMPT.replace("{lang}", LANGUAGE_LABELS.get(language, language))
              .replace("{user}", _user_name()))
    return call_llm([
        {"role": "system", "content": prompt},
        {"role": "user", "content": user_prompt},
    ], max_tokens=1500, temperature=0.2, conv_id="ame-app-living-memory",
        model=model, reasoning=None)


def _extract_json(text: str) -> dict | None:
    """The reply's JSON, normalized to {"operations": [...]} (also accepts the
    old Spanish key "operaciones"). None if invalid or a refusal."""
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(0))
    except ValueError:
        return None
    ops = parsed.get("operations", parsed.get("operaciones"))
    return {"operations": ops} if isinstance(ops, list) else None


def _field(op: dict, english: str, spanish: str):
    return op.get(english, op.get(spanish))


def apply_operations(ops: list) -> list[str]:
    """Apply validated operations and return a readable log. Malformed
    operations, or ones pointing at facts that don't exist, are ignored."""
    current = {s: dict(e, facts=list(e["facts"])) for s, e in entries().items()}
    by_name = {canon._norm(e["name"]): s for s, e in current.items()}
    touched, log = set(), []

    def find(name):
        n = canon._norm(name or "")
        if n in _US_NAMES:
            return ALWAYS_ENTRY
        return by_name.get(n)

    for op in ops:
        if not isinstance(op, dict):
            continue
        action = _ACTIONS.get(str(_field(op, "action", "accion") or "").lower())
        entity = str(_field(op, "entity", "entidad") or "").strip()
        fact = str(_field(op, "fact", "hecho") or "").strip()
        slug = find(entity)
        if action == "create":
            if slug or not entity or not fact:
                action = "add"                  # already exists: treat as add
            else:
                slug = _slug(entity)
                keys = _field(op, "keys", "claves") or []
                current[slug] = {"slug": slug, "name": entity,
                                 "keys": [k for k in keys if isinstance(k, str)], "facts": []}
                by_name[canon._norm(entity)] = slug
        if not slug:
            continue
        if slug not in current:                  # us.md doesn't exist yet
            current[slug] = {"slug": slug, "name": "Ame and the user", "keys": [], "facts": []}
        facts = current[slug]["facts"]
        name = current[slug]["name"]
        if action in ("add", "create"):
            if fact and fact not in facts:
                facts.append(fact)
                touched.add(slug)
                log.append(f"+ {name}: {fact}")
        elif action == "replace":
            old = str(_field(op, "old", "viejo") or "").strip()
            new = str(_field(op, "new", "nuevo") or "").strip()
            if old in facts and new:
                facts[facts.index(old)] = new
                touched.add(slug)
                log.append(f"~ {name}: {new}")
        elif action == "delete":
            old = str(_field(op, "old", "viejo") or "").strip()
            if old in facts:
                facts.remove(old)
                touched.add(slug)
                log.append(f"- {name}: {old}")
    for slug in touched:
        _write_entry(current[slug])
    return log


KEEP_NEWEST = 8                   # newest facts kept word for word when condensing


def _fits(facts: list[str]) -> bool:
    return len("\n".join(f"- {f}" for f in facts)) <= ENTRY_CAP


def _condense_if_needed(language: str):
    """A file over ENTRY_CAP is condensed. The newest facts are kept word
    for word and only the older ones are merged (with the newest shown as
    reference, so an older fact they contradict is dropped or rewritten).
    A cut-off or oversized answer is never written: before this, every
    condense was cut at max_tokens and the cut part was the newest (a new
    couple, a first night together), so the memory kept forgetting the
    present."""
    lang = LANGUAGE_LABELS.get(language, language)
    for entry in list(entries().values()):
        if _fits(entry["facts"]):
            continue
        older, newest = entry["facts"][:-KEEP_NEWEST], entry["facts"][-KEEP_NEWEST:]
        budget = max(600, ENTRY_CAP // 2 - len("\n".join(newest)))
        facts = None
        if older:
            try:
                reply = call_llm([
                    {"role": "system", "content": (
                        f"Condense the OLDER facts of this memory list to under {budget} "
                        f"characters, in {lang}. Merge duplicates; keep every concrete fact "
                        "that still matters (names, places, objects, promises, how it all "
                        "began). The NEWER facts are the present: drop or rewrite any older "
                        "fact they contradict or replace (e.g. 'she has no boyfriend' once "
                        "they are a couple). Output only the condensed older facts, one per "
                        "line starting with '- '.")},
                    {"role": "user", "content": "OLDER FACTS:\n" + "\n".join(f"- {f}" for f in older)
                     + "\n\nNEWER FACTS (kept as they are, for reference):\n"
                     + "\n".join(f"- {f}" for f in newest)},
                ], max_tokens=3000, temperature=0.2, conv_id="ame-app-living-memory",
                    model=aux_model(db.get_settings().get("llm_provider", "grok")),
                    reasoning=None, strict=True)
                merged = [l[2:].strip() for l in (reply or "").splitlines()
                          if l.strip().startswith("- ") and l[2:].strip()]
                if len(merged) >= 3 and _fits(merged + newest):
                    facts = merged + newest
            except Exception as e:
                print(f"[living-memory] couldn't condense {entry['name']}: {e}")
        if facts is None:
            # Without AI: the oldest facts go first, the first one (how it
            # began) and the newest stay.
            facts = list(entry["facts"])
            while len(facts) > KEEP_NEWEST + 1 and not _fits(facts):
                facts.pop(1)
            print(f"[living-memory] {entry['name']}: oldest facts dropped to fit")
        _write_entry(dict(entry, facts=facts))
        print(f"[living-memory] condensed: {entry['name']} ({len(facts)} facts, "
              f"newest {min(KEEP_NEWEST, len(facts))} kept as they were)")


def repair_from_chapters(chapters: list[str], language: str) -> bool:
    """Once per install: the always-on file is brought up to date from every
    chapter summary, for installs whose condense step lost the newest facts."""
    entry = entries().get(ALWAYS_ENTRY)
    if not entry or not chapters:
        return True
    text = "\n\n".join(f"Chapter {i}: {c}" for i, c in enumerate(chapters, 1))[-INPUT_CAP:]
    lang = LANGUAGE_LABELS.get(language, language)
    try:
        reply = call_llm([
            {"role": "system", "content": (
                f"This is a memory list about a relationship, and the summaries of every "
                f"chapter of the story so far. Some recent events are missing from the "
                f"list and some facts are out of date. Output the corrected list in "
                f"{lang}, under {ENTRY_CAP * 9 // 10} characters, one fact per line "
                "starting with '- ': add what's missing (above all the recent turning "
                "points: what they are to each other now, promises, nicknames), rewrite "
                "or drop facts the chapters show are no longer true, merge duplicates. "
                "Intimate moments: say so briefly, without detail.")},
            {"role": "user", "content": "MEMORY LIST:\n" + _facts_text(entry)
             + "\n\nCHAPTERS:\n" + text},
        ], max_tokens=3500, temperature=0.2, conv_id="ame-app-living-memory",
            model=aux_model(db.get_settings().get("llm_provider", "grok")),
            reasoning=None, strict=True)
    except Exception as e:
        print(f"[living-memory] repair postponed: {e}")
        return False
    facts = [l[2:].strip() for l in (reply or "").splitlines()
             if l.strip().startswith("- ") and l[2:].strip()]
    if len(facts) < 5 or not _fits(facts):
        print("[living-memory] repair postponed: unusable answer")
        return False
    _write_entry(dict(entry, facts=facts))
    print(f"[living-memory] repaired from {len(chapters)} chapters: {len(facts)} facts")
    return True


def init() -> None:
    """Called at startup. Without a cursor yet, it starts at the last
    existing message: 0 on a fresh install, so the story is processed from
    its first message; on a chat that existed before living memory, its past
    isn't re-read on its own (that would spend credit) — see
    seed_memory.py."""
    _migrate_old_layout()
    if "cursor_id" not in _read_state():
        _save_state({"cursor_id": _max_id(), "ts": time.time()})


def consolidate(force: bool = False) -> list[str]:
    """Read the new messages and update the files. Safe to call from
    background_tasks: if a consolidation is already running, it returns."""
    if not _lock.acquire(blocking=False):
        return []
    try:
        state = _read_state()
        if "cursor_id" not in state:
            init()                      # normally app startup already did it
            state = _read_state()
        rows = _messages_since(state["cursor_id"])
        if not rows or (len(rows) < CONSOLIDATE_EVERY and not force):
            return []
        language = db.get_settings().get("language", "en")

        # Size-limited batch; the rest waits for next time.
        batch, total = [], 0
        for r in rows:
            c = r["content"]
            if total + len(c) > INPUT_CAP and batch:
                break
            batch.append(r)
            total += len(c)
        speaker = {"user": _user_name(), "assistant": "Ame"}
        messages_text = "\n\n".join(f"[{r['id']}] {speaker.get(r['role'], r['role'])}: {r['content']}"
                                    for r in batch)

        all_entries = entries()
        normalized = canon._norm(messages_text)
        relevant = [e for s, e in all_entries.items()
                    if s == ALWAYS_ENTRY or e["pattern"].search(normalized)]
        prompt = ("EXISTING FILES: " + ", ".join(e["name"] for e in all_entries.values())
                  + "\n\nCURRENT RELEVANT FILES:\n"
                  + ("\n\n".join(f"### {e['name']}\n{_facts_text(e)}" for e in relevant) or "(none)")
                  + "\n\nNEW MESSAGES:\n" + messages_text)
        print(f"[living-memory] reading {len(batch)} new messages "
              f"({len(relevant)} relevant files)…")
        try:
            parsed = _extract_json(_call(prompt, language))
        except Exception as e:
            print(f"[living-memory] consolidation failed, will retry later: {e}")
            return []
        if parsed is None:
            # Invalid reply or refusal: move on anyway so it never gets stuck
            # (the messages are still in the database, summaries and search).
            print("[living-memory] invalid reply or refusal — skipping this batch")
            log = []
        else:
            log = apply_operations(parsed["operations"])
            for line in log:
                print("[living-memory] " + line)
            if not log:
                print("[living-memory] nothing new worth remembering in this batch")
        _save_state({"cursor_id": batch[-1]["id"], "ts": time.time()})
        _condense_if_needed(language)
        return log
    finally:
        _lock.release()
