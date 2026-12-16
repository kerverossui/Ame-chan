"""
re_embed_all.py — one-off migration of ame.db (run with the app STOPPED).

REQUIRED STEP after the 2026-08-18 embedding-model change (design audit,
section 7): memory.py went from "all-MiniLM-L6-v2" (mostly English) to
"paraphrase-multilingual-MiniLM-L12-v2" (covers es/en/it/ja/ko/zh). Both
models return vectors of the SAME dimension (384) — which means
semantic_search() treats them as comparable when they are not: they are
two different semantic spaces, and mixing old embeddings (previous model)
with new ones (current model) in the same similarity search corrupts the
results SILENTLY, with no error or warning. This script recomputes the
embedding of ALL messages in the `messages` table with the new model, so
the whole database lives in one coherent vector space again.

Same guards as clean_suffix.py: it refuses to run if ame.db isn't in the
current folder (avoids accidentally creating an empty database), and
says where to run it.

USAGE — important: first go into the project folder (where main.py and
ame.db are), with the app STOPPED (so it doesn't clash with the writes of
a turn in progress), and only then run:
    python re_embed_all.py
"""

import os
import sys
import time

DB = "ame.db"
MODEL_NAME = "paraphrase-multilingual-MiniLM-L12-v2"  # same name as
                                                          # _EMBEDDING_MODEL_NAME en memory.py

if not os.path.exists(DB):
    sys.exit(
        "ERROR: ame.db not found in this folder.\n"
        "First go into the project folder (where main.py is)\n"
        "and only then run: python re_embed_all.py\n"
        "And make sure the app is STOPPED before running this."
    )

try:
    from sentence_transformers import SentenceTransformer
    import numpy as np
except ImportError:
    sys.exit(
        "ERROR: this Python doesn't have sentence_transformers installed.\n"
        "Activate the project's venv first:\n"
        "  source venv/bin/activate   (Windows: venv\\Scripts\\activate)\n"
        "and only then run: python re_embed_all.py"
    )

import sqlite3

print(f"Loading the new model ({MODEL_NAME})... this can take a "
      "moment the first time (it is downloaded once, then it stays "
      "in the local cache).")
_model = SentenceTransformer(MODEL_NAME)


def embed(text: str) -> bytes:
    return _model.encode(text, normalize_embeddings=True).astype(np.float32).tobytes()


conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row

total = conn.execute("SELECT COUNT(*) c FROM messages").fetchone()["c"]
if total == 0:
    print("ame.db has no messages yet. Nothing to re-embed.")
    conn.close()
    sys.exit(0)

print(f"\nThis will recompute the embedding of the {total} messages in "
      "ame.db with the new model. The message text is NOT touched "
      "at all — only the semantic-search vector.")
confirm = input("Are you sure the app is stopped and you want to continue? [y/N]: ").strip().lower()
if not confirm.startswith("y"):
    print("Cancelled. Nothing was touched.")
    conn.close()
    sys.exit(0)

rows = conn.execute("SELECT id, content FROM messages ORDER BY id").fetchall()

start = time.time()
BATCH = 200  # commit every so often instead of at the end — if something stops
             # halfway (Ctrl+C, power cut), the progress already made
             # isn't lost; the remaining messages simply keep the
             # old embedding until the next run.
for i, r in enumerate(rows, start=1):
    vec = embed(r["content"])
    conn.execute("UPDATE messages SET embedding = ? WHERE id = ?", (vec, r["id"]))
    if i % BATCH == 0:
        conn.commit()
        elapsed = time.time() - start
        rate = i / elapsed if elapsed > 0 else 0
        eta = (total - i) / rate if rate > 0 else 0
        print(f"  {i}/{total} ({rate:.1f} msg/s, ~{eta:.0f}s left)")

conn.commit()
conn.close()
elapsed = time.time() - start
print(f"\nDone. {total} messages re-embedded in {elapsed:.0f}s. "
      "Start the app normally — semantic search already uses the "
      "multilingual model end to end.")
