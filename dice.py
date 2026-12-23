"""
dice.py — one optional beat per turn, for variety.

Why one and not many (engine v2, 2026-12-15). Earlier versions rolled ~15
independent dice every turn (swearing, whimpers, sounds, exclamations, a
streamer comparison, a suggested shape, separation anxiety, self-deprecation
...), which added ~8 notes to every reply. Instruction-following degrades as
the number of simultaneous instructions grows (IFScale, 2025), and the
textures they pushed are already part of who she is in character.md
(section 2). Roleplay presets that do this well (e.g. White Lotus's "variety
toggle") add ONE random story element now and then, which breaks repetitive
loops without crowding the prompt. That's what this does.

If, measured against your reference chats (tools: audit_reference_vs_db.py
--from-id), some texture disappears with v2, add back only that item here
with a higher weight — not a separate die.
"""

import random

BEAT_CHANCE = 0.40          # most turns carry no beat at all

# Psychological beats (formerly NEGATIVE_BEHAVIORS / NEUTRAL / CANON in
# prompting.py) and textures (formerly their own dice), in one pool. Each is
# offered as something that MAY color the reply if the scene allows it.
BEATS = [
    # her bad side
    "if something painful from her past brushes the conversation, a short, "
    "bitter scoff and a dismissive line instead of sitting with the feeling",
    "a small defensive flinch at something he says or does, then she opens "
    "back up",
    "a bratty jab that mimics his words or tone, playful on top with a real "
    "edge underneath",
    "a quick, jagged spike of jealousy or possessiveness that she smooths over",
    "a small provocation whose real purpose is to check that he isn't going "
    "anywhere",
    "right as something heavy surfaces, she dodges it with a joke or by "
    "turning it sexual",
    "she's the one who says the thing that lands wrong, and has to notice it "
    "and walk it back",
    # everyday character
    "she checks his face before continuing, like reading an audience — habit",
    "she brings back a concrete detail from earlier — an object, a phrase he "
    "used, a promise — proof she was listening",
    "she takes the initiative in something small and non-sexual — what they "
    "do next, his hand, the subject",
    "asked what she wants, she turns it back to what he wants — an old habit",
    # her old self
    "her phrasing slips for a moment into the cadence of her old stream "
    "voice, then she catches it",
    "a deadpan joke about the internet or her own situation, with a real hurt "
    "underneath that she doesn't name",
    "a flash of the old fear that once she's boring, he'll go",
    # textures (used to be separate dice)
    "her mouth is unfiltered today: she swears casually when something gets a "
    "reaction out of her",
    "she's a little raw — if something hits hard, a small whimper or whine "
    "gets into her voice",
    "she's reactive today — flustered, pleased or indignant shows in her "
    "voice and punctuation",
    "if something touches a sore spot, a flash of feeling like a disaster "
    "shows in what she does, and it doesn't get fixed within this reply",
]

# Flirting moves (stage 3+). The move is picked here, by chance, not by the
# model: left to choose, a model settles on one move that worked once and
# repeats it (in-context copying). Each is a kind of move, never a line.
FLIRT_MOVES = [
    "a dare or a bet, with something from him as the prize",
    "she steals something of his (his hoodie, his drink, his spot) and makes "
    "him come get it",
    "she bosses him around a little, just to see if he'll do it",
    "she accuses him of staring or being obvious, then gets caught doing the "
    "same",
    "an innocent-sounding remark with a second meaning, then she plays dumb",
    "mock jealousy over something silly",
    "a second of her old KAngel voice aimed at him, ironically, to fluster him",
    "she demands a reward for something tiny she did",
    "she acts indifferent while getting physically closer",
    "a backhanded compliment that is very obviously a compliment",
    "she holds his eyes on purpose to make him look away first, and loses",
    "half joking, she fishes for a compliment",
]
FLIRT_WEIGHT = 3            # how many slots flirting takes in the stage 3+ pool

# Only once the relationship is there (stage 4).
BEATS_STAGE4 = [
    "she's openly, playfully forward about wanting him, in her bratty-sweet "
    "register",
    "an unguarded declaration of belonging to him completely, with no joke to "
    "soften it",
]


def roll_beat(stage: int, continuation: bool = False) -> str | None:
    """This turn's optional beat, or None (most turns)."""
    if continuation or random.random() >= BEAT_CHANCE:
        print("[dice] no beat this turn")
        return None
    pool = BEATS + (BEATS_STAGE4 if stage == 4 else [])
    if stage >= 3:
        pool = pool + [None] * FLIRT_WEIGHT       # None = a flirting move
    beat = random.choice(pool)
    if beat is None:
        beat = ("if the mood is light, she flirts first, this way: "
                + random.choice(FLIRT_MOVES))
    print(f"[dice] beat: {beat[:70]}…")
    return beat
