"""
Per-turn prompt assembly and the relationship stage.

The message array (cache-first: every provider here bills the part of a
request that repeats the start of an earlier one at a fraction of the price):

  1. system  → character.md, the canon, stage, the ongoing situation and
               what she knows about the user (changes almost never), then
               the memory block: story so far, latest chapters, us.md, pins,
               the people being talked about (changes once per fold — see
               consolidator.py).
  2. ...     → the conversation window, word for word. It starts at a fixed
               message and turns only add to its end, so all of it is served
               from cache until the next fold.
  3. user    → this turn: a <context> block (mode, time apart, people
               just named, relevant older moments), a <direction> block
               (short notes, like an author's note) and the user's message.

The per-turn block goes in the last user message, not in a second system
message, because some providers (DeepSeek among them) merge every system
message into the top of the prompt, which would break the cache every turn.

How the notes are written (here and in character.md):
  - explain the intent instead of stacking quotas and bans;
  - say what to do more than what not to do;
  - only send a note when it changes something this turn;
  - never talk to the model about percentages or "malformed" output, which
    leaks into the prose as stiffness.

The notes follow one rule (engine v2): code tells the model only what it
can't see for itself — time, timing, mode, memory, measured repetition —
plus at most one random beat (dice.py). Interpreting what the user wrote and
reacting to it in character is the model's job, guided by character.md.

Related: dice.py (the optional beat), consolidator.py (window and memory),
enforcers.py (post-processing), canon.py and living_memory.py.
"""

import base64
import os
import re
from datetime import datetime

import canon
import consolidator
import database as db
import sprites as sprites_lib
import living_memory
import memory
from dice import roll_beat
from app_config import (
    BASE_DIR,
    DIALOGUE_FORMAT_BY_LANG,
    LANGUAGE_INSTRUCTIONS,
    ONGOING_CONTEXT,
    SYSTEM_PROMPT,
    get_pronouns,
    lang_fallback_key,
    model_supports_images,
    personalize,
)

# ────────────────────────────────────────────────────────────────
# Relationship stage — deterministic; the model never guesses it
# ────────────────────────────────────────────────────────────────
# The model only sees the conversation window: without this fact it drifts
# back to "wary". Thresholds by number of her replies; lower them to move
# faster. stage_override (1-4) overrides the computation; 0 = automatic.
STAGE_THRESHOLDS = [
    (0,   1),   # 0-29    → STAGE 1 WARY
    (30,  2),   # 30-79   → STAGE 2 THAWING
    (80,  3),   # 80-159  → STAGE 3 OPEN
    (160, 4),   # 160+    → STAGE 4 DEVOTED
]

STAGE_NAMES = {1: "Wary", 2: "Thawing", 3: "Open", 4: "Devoted"}


def get_relationship_stage() -> tuple[int, bool]:
    """Returns (stage, manual)."""
    override = db.get_settings().get("stage_override") or 0
    if override in (1, 2, 3, 4):
        return int(override), True
    n = db.count_messages(role="assistant")
    stage = 1
    for threshold, s in STAGE_THRESHOLDS:
        if n >= threshold:
            stage = s
    return stage, False


# ────────────────────────────────────────────────────────────────
# Repetition guard — things she already used in the recent buffer
# ────────────────────────────────────────────────────────────────
# Props that became crutches in real conversations. A prop counts as used
# if ANY of its variants (in any supported language) shows up.
_OVERUSED_PROP_GROUPS = {
    "fan": ["ventilador", "fan", "扇風機", "선풍기", "风扇"],
    "fridge": ["nevera", "refrigerador", "heladera", "fridge", "refrigerator",
               "冷蔵庫", "냉장고", "冰箱"],
    "egg": ["huevo", "huevos", "egg", "eggs", "卵", "たまご", "계란", "鸡蛋"],
    "surgical_soap": ["jabón quirúrgico", "surgical soap", "手術用石鹸",
                       "수술용 비누", "外科肥皂"],
    "coffee": ["café", "coffee", "コーヒー", "커피", "咖啡"],
    "cinnamon": ["canela", "cinnamon", "シナモン", "계피", "肉桂"],
}


def _scan_recent_props(recent: list[dict]) -> list[str]:
    """Which crutch props already appear in her recent replies (the word as
    it was seen, in whatever language)."""
    text = " ".join(
        m["content"].lower() for m in recent if m["role"] == "assistant"
    )
    found = []
    for synonyms in _OVERUSED_PROP_GROUPS.values():
        for word in synonyms:
            w = word.lower()
            # Whole-word match for Latin words ("fan" must not hit
            # "fantastic"); plain substring for CJK, which has no spaces.
            hit = (re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", text)
                   if all(ord(c) < 0x3000 for c in w)
                   else w in text)
            if hit:
                found.append(word)
                break
    return found


# Words that name a job. Not "shift"/"office"/"turno": "she shifts" and
# "su turno" are everyday words and would fire the job note on replies that
# never mention his work.
_JOB_TITLE_WORDS = {"doctor", "doc", "doctora", "doctorcito", "médico", "medico",
                    "medical", "médica", "medica", "nurse", "enfermero",
                    "enfermera", "teacher", "profe", "officer", "engineer",
                    "ingeniero", "chef", "hospital", "patients", "pacientes",
                    "surgeon", "cirujano", "clinic", "clínica"}
_BIO_STOP = {"who", "into", "and", "the", "with", "from", "that", "this", "about",
             "loves", "likes", "really", "very", "also", "games", "anime",
             "manga", "music", "una", "que", "con", "para", "por", "los", "las",
             "del", "muy", "también"}


def _profile_terms(profile: dict) -> set[str]:
    """Words that identify the user's job: the job titles above plus the
    content words of their bio (hobbies excluded)."""
    bio = (profile.get("user_bio") or "").lower()
    words = {w for w in re.findall(r"[a-záéíóúñ]{5,}", bio) if w not in _BIO_STOP}
    return words | _JOB_TITLE_WORDS if bio else set()


def _terms_re(terms: set[str]) -> re.Pattern:
    return re.compile(r"(?<!\w)(" + "|".join(map(re.escape, sorted(terms))) + r")(?!\w)")


def _recent_mentions(recent: list[dict], terms: set[str], n: int = 3) -> int:
    """In how many of her last n replies at least one of `terms` appears."""
    replies = [m["content"].lower() for m in recent if m["role"] == "assistant"][-n:]
    pat = _terms_re(terms)
    return sum(1 for r in replies if pat.search(r))


# When HE says these, the scene is about his work (too ambiguous to count
# in her narration: "she shifts", "su turno").
_WORK_WORDS = {"work", "job", "shift", "shifts", "office", "trabajo", "chamba",
               "turno", "guardia", "oficina", "lavoro", "ufficio"}


def mentions_job(text: str, profile: dict, user_side: bool = True) -> bool:
    terms = _profile_terms(profile)
    if not terms:
        return False
    if user_side:
        terms = terms | _WORK_WORDS
    return bool(_terms_re(terms).search((text or "").lower()))


_QUOTED_RE = re.compile(r'(?m)["“]([^"“”\n]+)["”]|^[ \t]*—([^\n]+)')
_SPOKEN_SENT_SPLIT = re.compile(r"(?<=[.!?…])\s+")


def _you_openers(recent: list[dict], n: int = 3) -> float:
    """Average number of spoken sentences starting with "You" (or "Tú") in
    her last n replies."""
    replies = [m["content"] for m in recent if m["role"] == "assistant"][-n:]
    if not replies:
        return 0.0
    count = 0
    for r in replies:
        for m in _QUOTED_RE.finditer(r):
            line = (m.group(1) or m.group(2) or "").strip()
            for sent in _SPOKEN_SENT_SPLIT.split(line):
                if re.match(r"[.…\s]*(you|you're|you've|you'll|you'd|tú)\b",
                            sent, re.I):
                    count += 1
    return count / len(replies)


def _spoken_words(recent: list[dict], n: int = 2) -> float:
    """Average spoken words in her last n replies."""
    replies = [m["content"] for m in recent if m["role"] == "assistant"][-n:]
    if not replies:
        return 0.0
    total = 0
    for r in replies:
        for m in _QUOTED_RE.finditer(r):
            total += len(re.findall(r"[\w']+", m.group(1) or m.group(2) or ""))
    return total / len(replies)


# Narrating habits some models lean on: "comes out", "her voice <verb>",
# "before she can", "her whole body".
_HABIT_RE = re.compile(
    r"\b(comes? out|came out|her voice (comes|goes|is|drops|cracks|wavers|catches|"
    r"breaks|slips|turns)|before she (can|could|even|fully|decides)|without (her )?"
    r"(deciding|permission|meaning|say-so)|her whole (body|face)|for a beat|a beat)\b", re.I)


def _habit_count(recent: list[dict], n: int = 3) -> int:
    replies = [m["content"] for m in recent if m["role"] == "assistant"][-n:]
    return sum(len(_HABIT_RE.findall(_QUOTED_RE.sub(" ", r))) for r in replies)


_PHRASE_STOP = {
    "the", "a", "an", "and", "or", "but", "to", "of", "in", "on", "at", "for",
    "her", "his", "him", "she", "he", "it", "its", "is", "was", "that", "this",
    "with", "like", "just", "so", "be", "i", "you", "me", "my", "your", "up",
    "out", "into", "as", "by", "from", "not", "no", "all", "one", "what",
    "la", "el", "los", "las", "un", "una", "de", "del", "que", "y", "o", "en",
    "se", "le", "lo", "su", "sus", "con", "por", "para", "es", "no", "al",
    "il", "di", "che", "e", "non", "per",
}


def _repeated_phrases(recent: list[dict], n: int = 30, limit: int = 5) -> list[str]:
    """Word sequences (4 words) that her replies keep reusing — "just enough
    to look at him", "la voz le sale". A phrase counts if it shows up in one
    of her last three replies AND either in another of the last six or in
    three of the last thirty (crutches that come back every ten replies were
    invisible to a six-reply window: measured 2026-12-15, one phrase sat in
    15 of 200 real replies). It needs at least two real content words."""
    replies = [m["content"] for m in recent if m["role"] == "assistant"][-n:]
    if len(replies) < 2:
        return []
    seen: dict[str, set[int]] = {}
    for idx, r in enumerate(replies):
        clean = re.sub(r"«[^»]*»|\[\[[^\]]*\]\]", " ", r.lower())
        words = re.findall(r"[a-záéíóúñüàèìòù']+", clean)
        grams = {" ".join(words[i:i + 4]) for i in range(len(words) - 3)}
        for g in grams:
            ws = g.split()
            content = [w for w in ws if w not in _PHRASE_STOP and len(w) > 2]
            # "mug on the edge of the" is a fragment, not a phrase: skip grams that
            # end on a function word.
            if len(content) >= 2 and ws[-1] not in _PHRASE_STOP:
                seen.setdefault(g, set()).add(idx)
    last3 = set(range(max(0, len(replies) - 3), len(replies)))
    last6 = set(range(max(0, len(replies) - 6), len(replies)))
    hits = [g for g, ids in seen.items()
            if ids & last3 and (len(ids & last6) >= 2 or len(ids) >= 3)]
    # Overlapping 4-grams of one longer repeated phrase: keep one of each.
    hits.sort(key=lambda g: (-len(seen[g]), g))
    picked: list[str] = []
    limit = min(limit, 4)
    for g in hits:
        if not any(len(set(g.split()) & set(p.split())) >= 3 for p in picked):
            picked.append(g)
        if len(picked) >= limit:
            break
    return picked


_SENTENCE_END_RE = re.compile(r"(?<=[.!?…])\s+")


def _scan_recent_opening_lines(recent: list[dict], n: int = 3) -> list[str]:
    """First sentence of each of her last n replies, so the next one doesn't
    open the same way."""
    assistant_msgs = [m["content"] for m in recent if m["role"] == "assistant"]
    lines = []
    for content in assistant_msgs[-n:]:
        first = _SENTENCE_END_RE.split(content.strip(), maxsplit=1)[0].strip()
        if first and len(first) > 15 and first not in lines:
            lines.append(first[:160])
    return lines


# ────────────────────────────────────────────────────────────────
# Images
# ────────────────────────────────────────────────────────────────

def valid_upload_path(rel_path: str | None) -> str | None:
    """Absolute path if rel_path points INSIDE images/uploads, else None.
    Used by /chat (rejects the request) and image_path_to_data_uri."""
    if not rel_path:
        return None
    uploads = os.path.realpath(os.path.join(BASE_DIR, "images", "uploads"))
    abs_path = os.path.realpath(os.path.join(BASE_DIR, rel_path.lstrip("/")))
    if os.path.commonpath([uploads, abs_path]) != uploads:
        print(f"[security] image_path outside uploads rejected: {rel_path!r}")
        return None
    return abs_path


# Vision models bill an image by its size and shrink anything bigger anyway
# (Claude's standard tier caps the long edge at 1568 px; OpenAI tells you to
# resize before sending). A phone photo goes from several MB to a few
# hundred KB with no visible loss for what she needs to see.
MAX_IMAGE_EDGE = 1568


def _shrunk_jpeg(abs_path: str) -> bytes | None:
    """The image as JPEG, long edge ≤ MAX_IMAGE_EDGE, or None if it's
    already small enough (or Pillow can't read it)."""
    try:
        from io import BytesIO
        from PIL import Image
        with Image.open(abs_path) as im:
            if max(im.size) <= MAX_IMAGE_EDGE and os.path.getsize(abs_path) <= 1_500_000:
                return None
            im.seek(0)                                   # first frame of a GIF
            im = im.convert("RGBA")
            flat = Image.new("RGB", im.size, (255, 255, 255))   # transparency → white,
            flat.paste(im, mask=im.getchannel("A"))              # not black (drawings)
            flat.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE))
            out = BytesIO()
            flat.save(out, "JPEG", quality=88)
            return out.getvalue()
    except Exception as e:
        print(f"[image] couldn't shrink it, sending the original: {e}")
        return None


def image_path_to_data_uri(rel_path: str) -> str | None:
    """Turns /images/uploads/xxx.png into a base64 data URI (standard
    OpenAI-compatible format, valid for all engines), shrunk first if it's
    large. None if the file doesn't exist or lives outside images/uploads."""
    if not rel_path:
        return None
    abs_path = valid_upload_path(rel_path)
    if abs_path is None or not os.path.isfile(abs_path):
        return None
    small = _shrunk_jpeg(abs_path)
    if small is not None:
        return "data:image/jpeg;base64," + base64.b64encode(small).decode("utf-8")
    ext = os.path.splitext(abs_path)[1].lower().lstrip(".")
    mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png",
            "gif": "gif", "webp": "webp"}.get(ext, "png")
    with open(abs_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    return f"data:image/{mime};base64,{b64}"


# ────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────

_STREAM_START_RE = re.compile(
    r"\b(start(s|ed|ing)?|begin(s|ning)?|open(s|ed)?|turn(s|ed)? on|boot(s|ed)? up|resume(s|d)?)\b"
    r"[^.!?\n*]{0,30}\b(stream(ing)?|live|broadcast)\b"
    r"|\b(stream|broadcast)\s+(starts?|begins?|again|is live|goes live)\b"
    r"|\b(go(es)?|went|going)\s+live\b|\bon air\b"
    r"|\btransform(s|ed)?\s+into\b[^.!?\n*]{0,30}\bkangel\b|\bkangel\s+(appears|is back|returns)\b"
    r"|\bring ?light\s+(clicks|turns|switches|flicks)\s+on\b"
    r"|\b(empieza|inicia|comienza|prende|abre|arranca|retoma)\w*\s+(el |un |otro |de nuevo el )?(stream|directo|en vivo|live)"
    r"|\bse transforma en\b[^.!?\n*]{0,20}\bkangel\b|\bkangel aparece\b"
    r"|\b(inizia|comincia|avvia|riprende)\w*\s+(la |lo |una )?(diretta|stream|live)",
    re.IGNORECASE)
_STREAM_END_RE = re.compile(
    r"\b(stream(ing)?|live|broadcast)\b[^.!?\n*]{0,25}\b(stops?|stopped|ends?|ended|is over|cuts? (out|off)|goes (off|dark|offline)|shuts? (down|off))\b"
    r"|\b(end(s|ed)?|stop(s|ped)?|close(s|d)?|turn(s|ed)? off|shut(s)? (down|off)|kill(s|ed)?)\b[^.!?\n*]{0,20}\b(the |her )?(stream|broadcast|live)\b"
    r"|\b(goes|went|going) offline\b"
    r"|\b(termina|acaba|corta|apaga|cierra|para)\w*\s+(el )?(stream|directo|en vivo|live)"
    r"|\bel (stream|directo)\s+(termina|se corta|acaba|se apaga|se cae)"
    r"|\b(chiude|termina|finisce)\w*\s+(la |lo )?(diretta|stream|live)",
    re.IGNORECASE)


def stream_cue(text: str) -> str | None:
    """"start" / "end" when the user's message itself starts or ends the
    stream, else None. End wins if both appear ("ends the stream and
    starts dinner" is an end)."""
    if not text:
        return None
    if _STREAM_END_RE.search(text):
        return "end"
    if _STREAM_START_RE.search(text):
        return "start"
    return None


def _is_remember_query(text: str) -> bool:
    """Detects when the user is asking her to remember something."""
    t = text.lower()
    triggers = [
        "recuerdas", "recuerde", "te acuerdas", "se te acuerda", "te acuerda",
        "olvidaste", "remember", "do you recall", "can you remember",
        "ricordi", "ti ricordi",
    ]
    return any(x in t for x in triggers)


def add_turn_note(messages: list, note: str) -> list:
    """Returns a copy of `messages` with `note` added to the <direction>
    block of the final user turn (used for the one-off retry instruction in
    main.py). Falls back to appending a system message if the last turn
    isn't in the expected shape."""
    out = [dict(m) for m in messages]
    last = out[-1] if out else None
    if last and last.get("role") == "user":
        content = last["content"]
        if isinstance(content, str) and "</direction>" in content:
            last["content"] = content.replace(
                "</direction>", f"- {note}\n</direction>", 1)
            return out
        if isinstance(content, list):
            parts = [dict(p) for p in content]
            for p in parts:
                if p.get("type") == "text" and "</direction>" in p.get("text", ""):
                    p["text"] = p["text"].replace(
                        "</direction>", f"- {note}\n</direction>", 1)
                    last["content"] = parts
                    return out
    out.append({"role": "system", "content": note})
    return out


# ────────────────────────────────────────────────────────────────
# Message assembly
# ────────────────────────────────────────────────────────────────

def _stable_prefix(profile: dict, stage: int) -> str:
    """The cached system prompt. Nothing here may change between turns
    (except when the stage, situation or profile really change)."""
    # character.md keeps a {{user}} placeholder in its canon text; resolve
    # it here (stable per profile, so the cache isn't affected).
    name = (profile.get("user_name") or "").strip()
    system = SYSTEM_PROMPT.replace("{{user}}", name or "the user")
    system += canon.always_block()

    system += "\n\n## Current relationship stage\n"
    system += (
        f"Stage {stage} — {STAGE_NAMES[stage]}. This reflects where the "
        "relationship really is, including history that isn't in your "
        "context window. Write her at this stage from the first line of the "
        "session.\n"
    )

    # Emotions added in the Sprite Manager (images/sprites/custom_tags.json):
    # the model can only pick a tag it knows about.
    custom = sprites_lib.load_custom_tags()
    if custom:
        system += "\n## Extra sprite tags\nAlso available, same rules as section 9:\n"
        system += "".join(f"- {t}: {d}\n" for t, d in custom.items())

    if ONGOING_CONTEXT:
        system += "\n## Current situation\n"
        system += personalize(ONGOING_CONTEXT, profile).strip() + "\n"

    if (profile.get("user_name") or profile.get("user_bio")
            or profile.get("user_likes") or profile.get("user_dislikes")
            or profile.get("user_gender")):
        pn = get_pronouns(profile.get("user_gender"))
        system += "\n## The user — what she already knows\n"
        system += (
            "She already knows this, the way you'd know things about "
            "someone you live with; don't have her ask for it or act "
            "surprised by it. Use the name now and then, not in every line. "
            "This is background, not material for every reply: the job "
            "below comes up only when the scene is actually about it (he "
            "mentions work, leaves for it or comes back from it) — most "
            "replies don't touch it at all — and she never calls "
            f"{name or 'them'} by a job title.\n"
        )
        if profile.get("user_name"):
            system += f"- Name: {profile['user_name']}\n"
        system += f"- Pronouns: {pn['subj']}/{pn['obj']}/{pn['poss']}\n"
        if profile.get("user_bio"):
            system += f"- About them: {profile['user_bio']}\n"
        if profile.get("user_likes"):
            system += f"- Likes: {profile['user_likes']}\n"
        if profile.get("user_dislikes"):
            system += f"- Dislikes: {profile['user_dislikes']}\n"
    return system


def build_messages(user_input: str, image_path: str | None = None,
                   retrieval_query: str | None = None,
                   continuation: bool = False) -> tuple[list, dict]:
    """Builds the message array for one turn.

    retrieval_query: text used for the semantic memory search instead of
    user_input (/continue passes the end of her last reply).
    continuation: True for /continue — there is no new message from the
    user; the final turn asks her to keep going instead.

    Returns (messages, dice_state). dice_state carries what the
    post-processing in main.py needs."""
    # The window is read BEFORE the semantic search so the search excludes
    # exactly the messages that travel word for word.
    rows = consolidator.window_rows()
    recent = consolidator.window_messages(rows)

    query = retrieval_query or user_input
    if _is_remember_query(user_input):
        memories = memory.semantic_search(query, k=8, exclude_recent=len(recent))
    else:
        memories = memory.semantic_search(query, exclude_recent=len(recent))

    profile = db.get_profile()
    settings = db.get_settings()
    pn = get_pronouns(profile.get("user_gender"))
    user_label = (profile.get("user_name") or "").strip() or "the user"

    stage, _manual = get_relationship_stage()
    mem_block, sticky_people = consolidator.memory_block(rows, user_label)
    messages = [{"role": "system", "content": _stable_prefix(profile, stage) + mem_block}]
    messages += recent

    # ── <context>: what she knows / remembers for this turn ─────────
    context: list[str] = []
    pending_birthday_mark = False
    if db.is_birthday_today():
        if not db.birthday_already_greeted_this_year():
            context.append(
                f"Today is {user_label}'s birthday, and she hasn't "
                "celebrated it yet today. Make it part of this reply, in her "
                f"own words and grounded in who {pn['subj']} is to her — not "
                "a greeting-card line.")
            # Marked as greeted only in main.py, once the reply was saved.
            pending_birthday_mark = True
        else:
            context.append(
                f"It's still {user_label}'s birthday; she already celebrated "
                "earlier today. Background only — mention it in passing if "
                "it fits.")

    # The real date and time: the model can't know them, and holidays, the
    # night or a morning matter to her. Background, not a topic.
    now = datetime.now()
    context.append(f"Now, on {user_label}'s clock: {now.strftime('%A')}, {now.day} "
                   f"{now.strftime('%B %Y')}, {now.strftime('%H:%M')}. Background only.")

    gap = None if continuation else consolidator.time_apart_note(user_label)
    if gap:
        context.append(gap)

    # The persona is decided here from what the user writes, not left to the
    # model, which can miss "*she starts the stream*" and stay as Ame.
    mode_now = db.get_mode()
    cue = None if continuation else stream_cue(user_input)
    expected_mode = mode_now
    if cue == "start" and mode_now != "kangel":
        expected_mode = "kangel"
        context.append(
            f"Mode: {user_label} is describing her going LIVE right now. In "
            "this reply she becomes KAngel — the bright, performing stream "
            "persona talking to her chat — and the reply ends with a "
            "kangel_* sprite tag.")
    elif cue == "end" and mode_now == "kangel":
        expected_mode = "ame"
        context.append(
            f"Mode: {user_label} is describing the stream ending right now. "
            "In this reply KAngel drops away and she's Ame again, off "
            "camera; the reply ends with an ame_* sprite tag.")
    elif mode_now == "kangel":
        context.append(
            "Mode: she is LIVE on stream as KAngel right now. Write her in "
            "stream mode and use kangel_* sprite tags until the scene shows "
            "the stream ending.")
    else:
        context.append(
            "Mode: off stream (ordinary Ame). Use ame_* sprite tags unless "
            "the scene shows her going live.")

    # Story, pins, us.md and the people already being talked about are in the
    # cached memory block; here only what this turn adds: someone just named
    # (and, if canon.md grew too big to cache whole, their canon entry).
    _recent_texts = [m["content"] for m in recent]
    blocks = (
        canon.entries_block(user_input, _recent_texts)
        + living_memory.entries_block(user_input, _recent_texts, exclude=sticky_people)
    ).strip()
    if blocks:
        context.append(blocks)
    if memories:
        context.append(
            "Older moments that may be relevant now:\n" + "\n".join(
                f"- {('Ame' if m['role'] == 'assistant' else user_label)}: "
                + ("[…] " if m.get("fragment") else "")
                + m['content'][:700]
                + (" […]" if len(m['content']) > 700 or m.get("fragment") else "")
                for m in memories))

    # ── <direction>: this turn's notes ──────────────────────────────
    # Engine v2: code tells the model only what it can't see for itself
    # (time, timing, memory, mode, measured repetition) plus at most one
    # random beat. Reading the user's words and reacting to them is the
    # model's job, guided by character.md: a regex "emotion classifier" got
    # it wrong (measured 2026-12-15: "Whatever happens, I'll always love you"
    # read as dismissive) and its sample lines got copied.
    notes: list[str] = []

    if not continuation and db.recent_user_burst(len(user_input.strip())):
        notes.append(f"{user_label} has just sent several short messages in a "
                     "row, within a minute or so.")

    beat = roll_beat(stage, continuation)
    if beat:
        notes.append("One thing that could color this reply, only if the "
                     "scene allows it: " + beat + ".")

    # How much of her past she lets out depends on trust (character.md,
    # "The wound, now").
    if stage <= 2:
        notes.append(f"Stage {stage}: she keeps her past to herself — no stories "
                     "about streaming, the fall, P-chan or her childhood unless "
                     "asked directly, and then only a few words or a deflection. "
                     "The past can show in her body and thoughts, not in what "
                     "she tells him.")

    # Profile details (his job above all) tend to creep into every reply. If
    # either of her last two replies touched them, she leaves them alone
    # unless the user brings them up; the line editor also catches a job
    # title used as a name. These checks read her real last replies, not
    # the buffer, which can be short after a Recalibrate.
    try:
        history = db.get_last_assistant_replies(30)
    except Exception:
        history = [m for m in recent if m["role"] == "assistant"]
    job_terms = _profile_terms(profile)
    if job_terms and not continuation:
        hits = _recent_mentions(history, job_terms, n=2)
        if hits >= 1 and not mentions_job(user_input, profile):
            notes.append(f"She has brought up {user_label}'s job or profile "
                         "details in her last replies — leave them out this "
                         "time (no job-based nickname either) unless "
                         f"{user_label} brings it up.")

    # "You… You… You…" reads like a list of accusations.
    if not continuation and _you_openers(history) >= 1.2:
        # No sample lines: quoted examples in a note get copied verbatim.
        notes.append("Her last replies kept starting her lines with \"you\". "
                     "This time let her lines come from her own side — what "
                     "she wants, feels or notices.")
    # When she talks too much, the feeling belongs in the narration.
    live = db.get_mode() == "kangel"     # on stream she talks a lot on purpose
    if not continuation and not live and _spoken_words(history, n=2) > 55:
        notes.append("She has been talking a lot in her recent replies. This "
                     "time she speaks two or three times, each a complete, "
                     "natural sentence or two, and the narration carries the "
                     "rest.")
    # No examples quoted here on purpose (they'd be copied).
    if not continuation and _habit_count(history) >= 4:
        notes.append("Her recent replies keep narrating the sound of her voice "
                     "and her body acting on its own. This time show it only "
                     "through what she does and what she says.")
    # Crutch phrases go only to the line editor (when it's on), which swaps
    # them AFTER she has written. Quoting them in a note before she writes
    # didn't stop them (measured 2026-12-15: that note fired on 315 of 338
    # real turns and "just enough to look at him" still showed up in 15 of
    # 200 replies) and quoted wording tends to be echoed. Without the
    # editor, the general "keep the phrasing fresh" note below is the
    # guard; audit_reference_vs_db.py tracks the crutch rate.
    repeated = _repeated_phrases(history)

    overused = _scan_recent_props(recent[-12:])   # same reach as the old 12-message buffer
    if overused:
        notes.append("Recently used details to leave alone this time: "
                     + ", ".join(overused) + ".")
    # Only when her openings actually repeat (two of the last three starting
    # with the same two words). Before v2 this note fired on every turn,
    # though her openings were varied (the most common opened 6.5% of 200
    # real replies).
    openers = _scan_recent_opening_lines(recent)
    starts = [" ".join(o.lower().split()[:2]) for o in openers]
    if len(starts) != len(set(starts)):
        # Only the first few words: quoting whole literary sentences here
        # primed the model to keep writing in exactly that register.
        heads = [" ".join(o.split()[:5]) + "…" for o in openers]
        notes.append("Her last replies began: "
                     + " | ".join(f'"{h}"' for h in heads)
                     + " — start this one differently.")

    if _is_remember_query(user_input):
        notes.append(f"{user_label} is asking her to remember something: "
                     "answer from her MEMORY (the story so far and the latest "
                     "chapters) and the older moments in <context>, as her own "
                     "lived memory, with concrete detail. If it isn't "
                     "there, she doesn't remember it well — don't invent it.")

    if settings.get("reduce_repetition"):
        notes.append("Keep the phrasing fresh — don't reuse sentence shapes or "
                     "lines from her recent replies.")
    if settings.get("dont_refuse"):
        notes.append("Stay in character and respond to the scene as written, "
                     "within the platform's terms of service.")
    if settings.get("custom_instruction"):
        notes.append(settings["custom_instruction"].strip())

    language = settings.get("language", "en")
    lang_instruction = LANGUAGE_INSTRUCTIONS.get(language, LANGUAGE_INSTRUCTIONS["en"])
    dialogue_format = DIALOGUE_FORMAT_BY_LANG.get(
        lang_fallback_key(language), DIALOGUE_FORMAT_BY_LANG["en"])
    # The voice reminder goes last-but-format on purpose: it is the one
    # thing every reply must get right (see section 2 of character.md).
    if expected_mode == "kangel":
        # On stream she talks a lot on purpose (character.md, section 7); the
        # off-stream voice note would fight that.
        notes.append(
            "Voice (see 'KAngel / stream mode'): she's live — bright, "
            "performing for her chat, and she talks a lot, in natural "
            "idiomatic speech; the real Ame shows only in the narration and "
            "the « » line, exactly one, mid-reply. Stop at a natural pause. "
            f"Never write {user_label}'s lines.")
    else:
        notes.append(
            "Voice (see 'How she talks'): her dialogue is natural, idiomatic "
            "speech, the way a native speaker of the reply's language really "
            "says it — complete sentences with the little everyday words, never "
            "clipped fragments or anything that sounds translated or subtitled; "
            "she speaks two to four times, sincere and from her own side, with "
            "the hesitation tender feeling has (\"...\") and the noise strong "
            "feeling makes (sounds, exclamation marks); playful when the mood "
            "allows, never a string of comebacks; the narration carries the feeling in full, "
            "flowing sentences, with one simile at most; exactly one « » line, "
            "mid-reply; about 200–300 words, stopping at a natural pause. "
            f"Don't restate what {user_label} just said; never write "
            f"{user_label}'s lines.")
    notes.append(
        "Language: " + lang_instruction
        + " Write the whole reply in it even if earlier messages are in "
          "another language.")
    notes.append("Format: " + dialogue_format
                 + " Always end with the [[sprite: tag]] line, every reply "
                   "— the app needs it to show her.")

    # ── Final user turn ─────────────────────────────────────────────
    parts = []
    if context:
        parts.append("<context>\n" + "\n\n".join(context) + "\n</context>")
    parts.append("<direction>\nNotes from the app for this reply (not "
                 f"something {user_label} said):\n"
                 + "\n".join(f"- {n}" for n in notes) + "\n</direction>")
    if continuation:
        parts.append(
            f"There's no new message from {user_label}. Continue her previous "
            "reply from exactly where it stopped — same moment, same format, "
            "no greeting, no recap, and none of her lines said again, not even "
            "reworded — with new narration and "
            "dialogue that moves the scene forward. About 200–300 words.")
    else:
        parts.append(f"<message from=\"{user_label}\">\n{user_input}\n</message>")
    final_text = "\n\n".join(parts)

    dice_state = {
        "language": language,
        "pending_birthday_mark": pending_birthday_mark,
        # For the line editor in main.py.
        "user_name": (profile.get("user_name") or "").strip(),
        "job_terms": (profile.get("user_bio") or "").strip()[:160],
        "job_in_message": (not continuation) and mentions_job(user_input, profile),
        "crutches": repeated,
        "live": expected_mode == "kangel",
        # Set only when the user's message itself starts or ends the
        # stream: sprites.resolve_sprite then holds the tag to that family.
        "stream_cue": cue,
        "expected_mode": expected_mode,
    }

    if image_path and not continuation:
        current_provider = settings.get("llm_provider", "grok")
        current_model = settings.get(f"{current_provider}_model", "")
        if model_supports_images(current_provider, current_model):
            data_uri = image_path_to_data_uri(image_path)
            if data_uri:
                messages.append({
                    "role": "user",
                    "content": [
                        {"type": "text", "text": final_text},
                        {"type": "image_url", "image_url": {"url": data_uri}},
                    ],
                })
                return messages, dice_state
        else:
            final_text += (
                "\n\n(An image was attached, but the current AI model can't "
                "see images, so it wasn't sent. She hasn't seen it — don't "
                "describe or react to it as if she had.)")
    messages.append({"role": "user", "content": final_text})
    return messages, dice_state
