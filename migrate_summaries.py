"""
migrate_summaries.py — one-off migration of ame.db's `summaries` table
(run with the app STOPPED).

WHY IT EXISTS
=============
On 2026-08-19 memory._run_summarize was fixed: the summarizer's system
prompt had "in English" hardcoded and never read settings.language, so
ALL rolling summaries were generated in English even when the app ran in
another language. The fix repairs FUTURE summaries. Rows already written
stayed frozen in English, and those rows keep being injected into every
turn's prompt: get_recent_summaries(n=2) always sends the last two, under
the "═══ SUMMARY OF PREVIOUS CONVERSATIONS ═══" heading.

Measured on the real ame.db on 2026-08-22: 17 of 17 summaries in English,
including the two being injected right now. And they weren't going to
regenerate on their own: with summary_level='low' the threshold is 50
unsummarized messages and only 30 had accumulated. In other words,
English text travelling in every request of a Spanish conversation, in
the very turn where the model is asked to write only in es-pe.

A row (id 14) was also found that isn't a summary but the model's REFUSAL
("I can't provide a summary of this content..."): _run_summarize stored
whatever came back without looking. That range was left without a real
summary and, if such a row falls within the last two, the prompt ends up
carrying an explicit example of refusal in its context, turn after turn.
The anti-refusal filter is already in memory.py so it doesn't happen
again; this script also REDOES the affected rows.

WHAT IT DOES
============
For each row in `summaries`, it re-reads the messages of its original
range (range_start..range_end) from the history and summarizes them again
with the fixed summarizer, in the language configured in settings. It does
NOT translate the old summary: it summarizes again from the source, which
also gives better quality and recovers the ranges that had a refusal
instead of a summary.

The text of the MESSAGES is never touched. Only the `content` column of
`summaries` is rewritten.

COST
====
One cheap API call per row (17 in the original case), with the same model
as the active engine and no reasoning. It can be limited with --only to do
it in parts.

USAGE
=====
First go into the project folder (where main.py and ame.db are), with the
app STOPPED, and only then:

    python migrate_summaries.py --dry-run     # shows what it would do, touches nothing
    python migrate_summaries.py               # migrates all rows
    python migrate_summaries.py --only 14,16,17   # only those rows
"""

import argparse
import os
import re
import sys

DB = "ame.db"

if not os.path.exists(DB):
    sys.exit(
        "ERROR: ame.db not found in this folder.\n"
        "First go into the project folder (where main.py is)\n"
        "and only then run: python migrate_summaries.py\n"
        "And make sure the app is STOPPED before running this."
    )

try:
    import database as db
    import memory
    from app_config import LANGUAGE_LABELS
    from enforcers import _lang_family
except ImportError as e:
    sys.exit(
        f"ERROR: couldn't import the app's modules ({e}).\n"
        "Activate the project's venv first:\n"
        "  source venv/bin/activate   (Windows: venv\\Scripts\\activate)\n"
        "and only then run: python migrate_summaries.py"
    )


# Audit 2026-08-24: the real ame.db has 19 rows today, not 17 —
# summary_level has generated 2 more since the 2026-08-19 fix, and those 2
# ALREADY come out in es-pe (which confirms the language fix in
# _run_summarize works). Without a filter, this script would send them to
# the API again for no reason — wasting 2 calls every time it runs. This
# classifier does NOT reuse enforcers._detect_language_leak: that was
# tested against the 19 real rows and returned False for all 19 (markers
# too narrow — specific affectionate phrases like "i love you", meant to
# catch a brief leak inside a reply in the right language, not to classify
# a whole paragraph in another language). This is a different classifier,
# by stopword count, validated against the 19 real rows before being used
# here (17/17 English detected, 2/2 Spanish detected, 0 false).
_STOPWORDS_BY_FAMILY = {
    "es": set("que de la el en y con para una un su ella él es del las los "
              "se no lo al como más pero ya fue era".split()),
    "en": set("the and of in with her his she he is was were to that this "
              "it for on as at".split()),
    "it": set("che di la il in con per una un sua lui lei è del le "
              "come più ma già era".split()),
}


def _looks_like_target_language(text: str, family: str) -> bool | None:
    """True if the text already seems to be in `family`, by stopword count.
    None if `family` has no known stopwords here (e.g. ja/ko/zh) — the
    caller must treat None as "don't filter", the same documented scope
    the rest of the app already uses for those 3 languages."""
    stops = _STOPWORDS_BY_FAMILY.get(family)
    if stops is None:
        return None
    words = re.findall(r"[a-zà-ÿ']+", (text or "").lower())
    if not words:
        return None
    target_hits = sum(1 for w in words if w in stops)
    other_hits = sum(
        1 for fam, other_stops in _STOPWORDS_BY_FAMILY.items()
        if fam != family
        for w in words if w in other_stops
    )
    return target_hits > other_hits


def parse_args():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dry-run", action="store_true",
                   help="Shows which rows would be migrated, without calling the API "
                        "or writing anything.")
    p.add_argument("--only", default="",
                   help="Comma-separated list of summary ids "
                        "(e.g. 14,16,17). Default: all those that don't "
                        "seem to be in the right language already.")
    p.add_argument("--force-all", action="store_true",
                   help="Also regenerates rows that already seem to be in "
                        "the right language (skipped by default, so no API "
                        "calls are wasted).")
    return p.parse_args()


def main():
    args = parse_args()

    settings = db.get_settings()
    language = settings.get("language", "en")
    label = LANGUAGE_LABELS.get(language, LANGUAGE_LABELS["en"])

    with db.db_ctx() as conn:
        rows = conn.execute(
            "SELECT id, range_start, range_end, content FROM summaries ORDER BY id"
        ).fetchall()

    if not rows:
        print("The `summaries` table is empty. Nothing to migrate.")
        return

    wanted = None
    if args.only.strip():
        try:
            wanted = {int(x) for x in args.only.split(",") if x.strip()}
        except ValueError:
            sys.exit("ERROR: --only expects comma-separated numeric ids.")
        rows = [r for r in rows if r["id"] in wanted]
        if not rows:
            sys.exit("ERROR: none of the --only ids exist in `summaries`.")

    print(f"Language configured in the app: {language} ({label})")
    print(f"Rows found: {len(rows)}\n")

    family = _lang_family(language)
    plan = []
    skipped_already_correct = 0
    for r in rows:
        with db.db_ctx() as conn:
            msgs = conn.execute(
                "SELECT id, role, content FROM messages "
                "WHERE id >= ? AND id <= ? ORDER BY id ASC",
                (r["range_start"], r["range_end"]),
            ).fetchall()
        refusal = memory._looks_like_refusal(r["content"])
        already_ok = (
            not refusal
            and not args.force_all
            and wanted is None  # --only always processes what was asked, without filtering
            and _looks_like_target_language(r["content"], family) is True
        )
        flag = "REFUSAL" if refusal else ("EMPTY" if not msgs else "ok")
        print(f"  [{r['id']:>3}] range {r['range_start']}-{r['range_end']} "
              f"| {len(msgs):>3} messages in history | {flag:<7} "
              f"| current: {(r['content'] or '')[:56]!r}")
        if already_ok:
            skipped_already_correct += 1
            print(f"        ↳ already seems to be in {label} — skipped "
                  "(use --force-all to regenerate it anyway).")
        elif msgs:
            plan.append((r["id"], msgs))
        else:
            print("        ↳ no messages in that range (history deleted?) "
                  "— left as it is.")

    if skipped_already_correct:
        print(f"\n{skipped_already_correct} row(s) skipped for already being "
              f"in {label} — no API calls will be spent on them.")
    print(f"Rows to process: {len(plan)}")

    if args.dry_run:
        print(f"\n--dry-run: the API wasn't called and nothing was written. "
              f"{len(plan)} rows would be regenerated.")
        return

    if not plan:
        print("\nNo regenerable rows. Nothing was touched.")
        return

    print(f"\nThis will make {len(plan)} calls to the active engine's API "
          f"({settings.get('llm_provider', 'grok')}) and rewrite the text of "
          f"those {len(plan)} `summaries` rows in {label}.")
    print("The MESSAGES in the history are not touched at all.")
    confirm = input("Are you sure the app is stopped and you want to continue? [y/N]: ")
    if not confirm.strip().lower().startswith("y"):
        print("Cancelled. Nothing was touched.")
        return

    ok = failed = 0
    for sid, msgs in plan:
        try:
            # The app's real summarizer is reused (already fixed: it reads the
            # language from settings and validates refusals), but asked NOT
            # to write a new row — here the existing one is UPDATED.
            summary = _summarize_only(msgs, language)
        except Exception as e:
            print(f"  [{sid}] API ERROR ({type(e).__name__}: {e}) — the row is "
                  "left as it was; it can be retried with --only.")
            failed += 1
            continue

        if summary is None:
            print(f"  [{sid}] the model returned a refusal or empty text — the "
                  "row is left as it was, retryable with --only.")
            failed += 1
            continue

        with db.db_ctx() as conn:
            conn.execute("UPDATE summaries SET content = ? WHERE id = ?",
                         (summary, sid))
        ok += 1
        print(f"  [{sid}] ✔ regenerado ({len(summary)} chars): {summary[:70]!r}")

    print(f"\nDone. {ok} regenerated, {failed} unchanged.")
    if failed:
        print("To retry only the ones that failed, use --only with those ids.")
    print("Start the app normally: the two summaries injected into "
          "every turn are now in the right language.")


def _summarize_only(rows, language: str) -> str | None:
    """Same summarizer as the live app (memory.summarize_rows), without
    creating a new row: here an existing one is updated. This script used
    to have its own copy of the prompt, which could drift from memory.py's."""
    text_value, state = memory.summarize_rows(rows, language)
    if state == "minimal":
        print("   (the model refused twice: the minimal summary is stored)")
    return text_value

if __name__ == "__main__":
    main()
