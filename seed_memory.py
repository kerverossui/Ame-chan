"""
seed_memory.py — run the living memory over past history.

The app folds messages into living memory on its own as they leave the
conversation window (consolidator.py). This script is for catching up on
messages that were already in ame.db before living memory existed. Run it
with the app STOPPED.

    python seed_memory.py --from 1 --dry-run   (only counts, spends nothing)
    python seed_memory.py --from 1             (processes up to the end)

Each batch (up to ~24,000 characters of messages) is ONE call to the cheap
model of the active provider.
"""
import argparse

import database as db
import living_memory


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="from_id", type=int, required=True,
                    help="first message id to process")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    db.init_db()
    living_memory._migrate_old_layout()
    rows = living_memory._messages_since(args.from_id - 1)
    calls, size = (1 if rows else 0), 0
    for r in rows:
        if size + len(r["content"]) > living_memory.INPUT_CAP and size:
            calls, size = calls + 1, 0
        size += len(r["content"])
    print(f"{len(rows)} messages from id {args.from_id} → about {calls} calls.")
    if args.dry_run or not rows:
        return
    living_memory._save_state({"cursor_id": args.from_id - 1, "ts": 0})
    while True:
        before = living_memory._read_state()["cursor_id"]
        log = living_memory.consolidate(force=True)
        print(f"batch up to id {living_memory._read_state()['cursor_id']}: {len(log)} changes")
        if living_memory._read_state()["cursor_id"] == before:
            break
    print("Done. Check the memories/ folder.")


if __name__ == "__main__":
    main()
