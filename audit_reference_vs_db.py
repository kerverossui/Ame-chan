"""
audit_reference_vs_db.py — reusable frequency audit: reference (Crushon
export) vs. real production (ame.db).

Same method already used by hand in the 2026-08-13 and 2026-08-18 audits
(regex counts over real turns, not "by eye") — this script keeps it as a
reusable tool instead of re-writing the parsing every time a new audit
is requested.

USAGE:
    python audit_reference_vs_db.py reference.txt
    python audit_reference_vs_db.py reference.txt --db /path/to/ame.db
    python audit_reference_vs_db.py --db ame.db          (production only,
                                                            no comparison)
    python audit_reference_vs_db.py reference.txt --sort gap
                                                           (sorts by the
                                                            biggest gap
                                                            first)
    python audit_reference_vs_db.py reference.txt --from-id 832
                                                           (only her replies
                                                            from message 832 on:
                                                            e.g. since engine v2)
    python audit_reference_vs_db.py reference.txt --to-id 831
                                                           (only before it)

Before/after an engine change: run it once with --to-id <last id before
the change> and once with --from-id <first id after it>, against the same
reference, and compare the two tables.

It doesn't need the app to be running (it reads ame.db directly,
read-only — it never writes anything to the database). It doesn't need
sentence_transformers or any other app dependency — standard library only.

HOW TO ADD A NEW CATEGORY:
    Add an entry to CATEGORIES below: name → regex (string, compiled
    with re.IGNORECASE). That's all — the next run includes it in the
    table, for the reference file AND for ame.db.
"""

import argparse
import re
import sqlite3
import sys

# ────────────────────────────────────────────────────────────────
# Measured categories — same criteria as the 2026-08-13 and 2026-08-18
# audits. Add/edit here, not in the rest of the script.
# ────────────────────────────────────────────────────────────────
CATEGORIES: dict[str, str] = {
    # Texture (audit 2026-08-13 — dice.py LAYER 2/4)
    "crude_language": r"\b(fuck\w*|shit\w*|bitch\w*|damn\w*|ass(hole)?|"
                       r"bastard|joder|mierda|puta\w*|carajo|coño|pinche)\b",
    "whimper_squeak": r"\b(whimper\w*|squeak\w*|whine\w*|mewl\w*|"
                       r"quejid\w*|gimote\w*|chillid\w*)\b",
    "exclamation": r"!",
    "short_dialogue_line": r'"[^"]{1,20}"',  # approximate: short quote

    # Psychological/narrative (audit 2026-08-18 — dice.py LAYER 1 +
    # new sections of character.md)
    "self_loathing_narration": r"\b(worthless|broken|pathetic|"
                                r"not good enough|disaster|failure|fraud|"
                                r"i don'?t deserve)\b",
    "manic_frantic_energy": r"\b(manic|mania|frantic|unhinged|feral)\b",
    "dissolution_imagery": r"\b(abyss|void|shatter(ing|ed)?|"
                            r"(fall|falling) apart|crack(s|ing|ed)?)\b",
    "validation_overwhelm": r"\b(marry me|will you marry|our wedding|"
                             r"our family|you'?re perfect|you'?re "
                             r"everything|i'?m so proud of you|you "
                             r"deserve (the world|everything))\b",
    "worship_goddess_register": r"\b(worship|goddess|kneel|good girl)\b",
    "dissociation": r"\b(stares? (blankly|at nothing)|far away|"
                     r"somewhere else|unfocused|zones? out|zoned out)\b",
    "spontaneous_guilt": r"(fuck.{0,15}i'?m sorry|guilt (drains|floods|"
                          r"hits)|pang of guilt)",
    "possessive_pride_claiming": r"\b(i'?m (fucking )?keeping you|"
                                  r"you'?re mine now|i claim you)\b",

    # Naturalness (audit 2026-12-15)
    "vocal_sound": r"\b(ugh+|mm+h*|hm+|a+h+|o+h+|a+gh+|n+gh+|haa+|hah|heh|ay+)\b",
    "two_plus_inner_voice": r"«[^»]*»[\s\S]*«",
    "crutch_just_enough_to_look": r"just enough to look",
}


# ────────────────────────────────────────────────────────────────
# Parsing of the reference file (Crushon export) — same criteria used
# by hand: each Ame turn starts on an "Ame-chan..." line and ends where
# the next one starts. The last paragraph of each block is the user's
# next message, not Ame's text, so it is discarded.
# ────────────────────────────────────────────────────────────────

def parse_reference_turns(path: str) -> list[str]:
    with open(path, encoding="utf-8") as f:
        text = f.read()
    lines = text.split("\n")
    header_re = re.compile(r"^Ame-chan")
    header_idx = [i for i, l in enumerate(lines) if header_re.match(l.strip())]
    if not header_idx:
        sys.exit(
            f"No 'Ame-chan...' header found in {path} — "
            "is it a Crushon export in the expected format? If the "
            "format changed, adjust header_re in this script."
        )
    header_idx.append(len(lines))

    turns = []
    for i in range(len(header_idx) - 1):
        chunk = lines[header_idx[i] + 1: header_idx[i + 1]]
        paras, cur = [], []
        for l in chunk:
            if l.strip() == "":
                if cur:
                    paras.append("\n".join(cur))
                    cur = []
            else:
                cur.append(l)
        if cur:
            paras.append("\n".join(cur))
        paras = [p for p in paras if p.strip() not in ("Change Model", "Continue")]
        if not paras:
            continue
        # the last paragraph is the user's next message; it is discarded
        ame_text = "\n\n".join(paras[:-1]) if len(paras) > 1 else ""
        if ame_text:
            turns.append(ame_text)
    return turns


# ────────────────────────────────────────────────────────────────
# Reading ame.db — READ-ONLY, never writes anything.
# ────────────────────────────────────────────────────────────────

def load_db_turns(db_path: str, from_id: int = 0, to_id: int = 10**12) -> list[str]:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.OperationalError:
        sys.exit(f"Couldn't open {db_path} read-only — does the path exist?")
    try:
        rows = conn.execute(
            "SELECT content FROM messages WHERE role = 'assistant' "
            "AND id >= ? AND id <= ?", (from_id, to_id)
        ).fetchall()
    except sqlite3.OperationalError as e:
        sys.exit(f"Error reading the messages table from {db_path}: {e}")
    finally:
        conn.close()
    return [r[0] for r in rows if r[0]]


# ────────────────────────────────────────────────────────────────
# Count + table
# ────────────────────────────────────────────────────────────────

def measure(turns: list[str]) -> dict[str, float]:
    n = len(turns)
    if n == 0:
        return {name: 0.0 for name in CATEGORIES}
    out = {}
    for name, pattern in CATEGORIES.items():
        rx = re.compile(pattern, re.IGNORECASE)
        hits = sum(1 for t in turns if rx.search(t))
        out[name] = hits / n * 100
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("reference", nargs="?", default=None,
                     help="Path to the reference .txt exported from Crushon (optional)")
    ap.add_argument("--db", default="ame.db", help="Path to ame.db (default: ./ame.db)")
    ap.add_argument("--sort", choices=["name", "gap"], default="name",
                     help="Table order: 'name' (alphabetical) or 'gap' "
                          "(biggest absolute gap first, requires --reference)")
    ap.add_argument("--from-id", type=int, default=0,
                     help="only her replies with this message id or later")
    ap.add_argument("--to-id", type=int, default=10**12,
                     help="only her replies up to this message id")
    args = ap.parse_args()

    db_turns = load_db_turns(args.db, args.from_id, args.to_id)
    db_pct = measure(db_turns)
    print(f"real ame.db: {len(db_turns)} Ame turns ('{args.db}')")

    if args.reference:
        ref_turns = parse_reference_turns(args.reference)
        ref_pct = measure(ref_turns)
        print(f"Reference: {len(ref_turns)} Ame turns ('{args.reference}')\n")

        rows = []
        for name in CATEGORIES:
            gap = ref_pct[name] - db_pct[name]
            rows.append((name, ref_pct[name], db_pct[name], gap))
        if args.sort == "gap":
            rows.sort(key=lambda r: abs(r[3]), reverse=True)
        else:
            rows.sort(key=lambda r: r[0])

        name_w = max(len(r[0]) for r in rows) + 2
        print(f"{'category':<{name_w}}{'reference':>12}{'ame.db':>10}{'gap':>10}")
        print("-" * (name_w + 32))
        for name, ref, dbv, gap in rows:
            flag = "  <-- big gap" if abs(gap) >= 15 else ""
            print(f"{name:<{name_w}}{ref:>11.1f}%{dbv:>9.1f}%{gap:>+9.1f}%{flag}")
    else:
        print()
        rows = sorted(db_pct.items(), key=lambda r: r[0])
        name_w = max(len(r[0]) for r in rows) + 2
        print(f"{'category':<{name_w}}{'ame.db':>10}")
        print("-" * (name_w + 12))
        for name, pct in rows:
            print(f"{name:<{name_w}}{pct:>9.1f}%")


if __name__ == "__main__":
    main()
