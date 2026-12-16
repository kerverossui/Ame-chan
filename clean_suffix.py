"""
clean_suffix.py — one-off cleanup of ame.db (run with the app STOPPED).

Removes the "*You are Ame (アメ), formerly the streamer...*" suffix that
ended up glued to the end of several user messages.

USAGE — important: first go into the project folder (where main.py and
ame.db are), and only then run:
    python clean_suffix.py
"""

import os
import re
import sqlite3
import sys

DB = "ame.db"

# Guard: if we're not in the right folder, sqlite3 would CREATE an empty
# ame.db here. Better to refuse and say so.
if not os.path.exists(DB):
    sys.exit(
        "ERROR: ame.db not found in this folder.\n"
        "First go into the project folder (where main.py is)\n"
        "and only then run: python clean_suffix.py"
    )

# Embeddings: if the current Python has sentence_transformers they are
# recomputed; if not, they are left NULL (those messages simply drop out
# of semantic search — a minor loss, the app keeps working perfectly).
# Model updated 2026-08-18 together with memory.py (design audit,
# section 7) — exactly the same name as _EMBEDDING_MODEL_NAME in
# memory.py, on purpose: if this script runs AFTER migrating with
# re_embed_all.py, it must keep producing vectors from the same model as
# the rest of the database, or the messages it cleans would silently end
# up in a different vector space from everything else, with no error.
try:
    from sentence_transformers import SentenceTransformer
    import numpy as np
    _model = SentenceTransformer("paraphrase-multilingual-MiniLM-L12-v2")
    def embed(text):
        return _model.encode(text, normalize_embeddings=True).astype(np.float32).tobytes()
    print("(embeddings will be recomputed)")
except ImportError:
    def embed(text):
        return None
    print("(sentence_transformers is not in this Python: the cleaned "
          "messages will drop out of semantic memory; everything "
          "else works the same)")

SUFFIX = re.compile(r"\s*\*?You are Ame \(アメ\).*$", re.DOTALL)

conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row
rows = conn.execute(
    "SELECT id, content FROM messages WHERE role='user' AND content LIKE '%You are Ame (アメ)%'"
).fetchall()

if not rows:
    print("No messages with the suffix. Nothing to clean.")
else:
    print(f"Messages to clean: {len(rows)}")
    for r in rows:
        clean = SUFFIX.sub("", r["content"]).strip() or "(message empty after cleanup)"
        conn.execute(
            "UPDATE messages SET content = ?, embedding = ? WHERE id = ?",
            (clean, embed(clean), r["id"]),
        )
        print(f"  id {r['id']}: {len(r['content'])} → {len(clean)} chars")
    conn.commit()
    print("Done. Start the app normally.")
conn.close()
