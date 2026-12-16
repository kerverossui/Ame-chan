"""
check_embeddings.py — checks WHICH model produced the embeddings stored in
ame.db (read-only; writes nothing).

WHY IT EXISTS
=============
On 2026-08-18 memory.py switched from "all-MiniLM-L6-v2" (trained on
English pairs) to "paraphrase-multilingual-MiniLM-L12-v2". Both return
384-dimension vectors, i.e. 1536 bytes per row — the SIZE doesn't tell
them apart. And they are different semantic spaces: mixing them makes
semantic_search() compare incomparable things without raising any error.
That's why re_embed_all.py is mandatory after that change.

The problem: there was no way to know whether that migration had run.
Audit 2026-08-22 on the real ame.db — 589 messages, 0 without an
embedding, all 589 exactly 1536 bytes. That fact fits both situations
(migrated or not). Worse: re_embed_all.py commits in batches of 200, so
if it stops halfway the database ends up with half of the rows in each
vector space, again with nothing to give it away.

WHAT IT DOES
============
Takes a random sample of messages, recomputes their embedding with the
CURRENT model in memory.py and compares it by dot product with the
stored vector (both are normalized, so the dot product is directly the
cosine similarity):

  ~1.00  → that vector was produced by this same model. Migration done.
  <0.90  → it was produced by another model. Run re_embed_all.py.

If the sample comes out mixed (some ~1.00 and some low), it's the
half-finished migration case: run re_embed_all.py again, in full.

USAGE
=====
With the project's venv activated, inside the project folder:

    python check_embeddings.py
    python check_embeddings.py --sample 50
"""

import argparse
import os
import random
import sys

DB = "ame.db"

if not os.path.exists(DB):
    sys.exit(
        "ERROR: ame.db not found in this folder.\n"
        "First go into the project folder (where main.py is)\n"
        "and only then run: python check_embeddings.py"
    )

try:
    import numpy as np
    import database as db
    import memory
except ImportError as e:
    sys.exit(
        f"ERROR: couldn't import the app's modules ({e}).\n"
        "Activate the project's venv first:\n"
        "  source venv/bin/activate   (Windows: venv\\Scripts\\activate)\n"
        "and only then run: python check_embeddings.py"
    )

MATCH_THRESHOLD = 0.90


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", type=int, default=12,
                        help="How many messages to sample (default: 12).")
    args = parser.parse_args()

    with db.db_ctx() as conn:
        total = conn.execute("SELECT COUNT(*) c FROM messages").fetchone()["c"]
        without_emb = conn.execute(
            "SELECT COUNT(*) c FROM messages WHERE embedding IS NULL"
        ).fetchone()["c"]
        dims = conn.execute(
            "SELECT LENGTH(embedding) d, COUNT(*) c FROM messages "
            "WHERE embedding IS NOT NULL GROUP BY d"
        ).fetchall()
        rows = conn.execute(
            "SELECT id, content, embedding FROM messages "
            "WHERE embedding IS NOT NULL"
        ).fetchall()

    print(f"Current model in memory.py: {memory._EMBEDDING_MODEL_NAME}")
    print(f"Messages in ame.db: {total}  |  without embedding: {without_emb}")
    print("Embedding sizes present: "
          + ", ".join(f"{r['d']} bytes ×{r['c']}" for r in dims))
    if without_emb:
        print(f"  Note: {without_emb} rows with a NULL embedding is NORMAL if the app "
              "has just replied — embed_deferred() fills them in the "
              "background right after the turn.")
    if not rows:
        print("\nNo embeddings stored yet. Nothing to check.")
        return

    print(f"\nLoading the model ({memory._EMBEDDING_MODEL_NAME})... the first "
          "time can take a while (~470MB download, then it stays cached).")
    memory.get_embedder()

    sample = random.sample(rows, min(args.sample, len(rows)))
    print(f"\nComparing {len(sample)} random messages against the current model:\n")

    matches = []
    for r in sample:
        stored = np.frombuffer(r["embedding"], dtype=np.float32)
        fresh = memory.embed(r["content"]).astype(np.float32)
        if stored.shape != fresh.shape:
            sim = float("nan")
            verdict = "DIFFERENT DIMENSION"
        else:
            sim = float(np.dot(stored, fresh))
            verdict = "coincide" if sim >= MATCH_THRESHOLD else "OTHER MODEL"
        matches.append(sim)
        print(f"  msg {r['id']:>5}  similarity={sim: .4f}  {verdict}")

    valid = [s for s in matches if s == s]  # discard NaN
    good = sum(1 for s in valid if s >= MATCH_THRESHOLD)
    print("\n" + "─" * 58)
    if valid and good == len(valid):
        print("✔ ALL vectors in the sample were produced by the current model.")
        print("  The embedding migration is done. No need to run "
              "re_embed_all.py.")
    elif good == 0:
        print("✘ NO vector in the sample matches the current model.")
        print("  re_embed_all.py was NOT run (or was run with another model).")
        print("  Semantic search is comparing two different vector spaces")
        print("  silently. Run re_embed_all.py with the app stopped.")
    else:
        print(f"⚠ MIXED SAMPLE: {good} of {len(valid)} match the "
              "current model.")
        print("  That's the pattern of a migration stopped halfway "
              "(re_embed_all.py")
        print("  commits in batches of 200). Run it again IN FULL with the "
              "app stopped.")
    print("─" * 58)


if __name__ == "__main__":
    main()
