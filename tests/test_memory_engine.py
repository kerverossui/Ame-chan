"""
Offline tests for the memory engine and the browser guard.

They copy the app to a temporary folder (your ame.db and memories/ are never
touched), replace the AI provider and the embedding model with fakes, and go
through the real endpoints. No internet, no credit spent.

    run_tests.bat / run_tests.sh     (or: python -m unittest discover -s tests -v)
"""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import types
import unittest

APP_SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_IGNORE = shutil.ignore_patterns("ame.db*", "memories", "__pycache__", "venv", "logs",
                                 "images", "tests", ".remote_access")
_WORK = tempfile.mkdtemp(prefix="ame_test_")
APP = os.path.join(_WORK, "app")
shutil.copytree(APP_SRC, APP, ignore=_IGNORE)
os.makedirs(os.path.join(APP, "static"), exist_ok=True)
for page in ("index.html", "sprites.html"):
    for where in (os.path.join(APP_SRC, "static", page), os.path.join(APP_SRC, page)):
        if os.path.exists(where):
            shutil.copy(where, os.path.join(APP, "static", page))
            break
sys.path.insert(0, APP)
os.chdir(APP)

import numpy as np  # noqa: E402


class _FakeEmbedder:
    def __init__(self, *a, **k):
        pass

    def _one(self, text):
        seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "little")
        v = np.random.default_rng(seed).standard_normal(384).astype(np.float32)
        return v / np.linalg.norm(v)

    def encode(self, texts, normalize_embeddings=True):
        return self._one(texts) if isinstance(texts, str) else np.stack([self._one(t) for t in texts])


_st = types.ModuleType("sentence_transformers")
_st.SentenceTransformer = _FakeEmbedder
sys.modules["sentence_transformers"] = _st

FOLD_REPLY = {"value": json.dumps({
    "summary": "They cooked ramen and he promised to take her to Akihabara.",
    "story_so_far": "They met on Dinder and live together in Tokyo.",
    "her_state": "Steadier than last week; long silences still unsettle her.",
    "operations": [{"action": "add", "entity": "us", "fact": "He promised Akihabara."}]})}
CALLS = []


class _Resp:
    status_code = 200
    headers = {}
    text = ""

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data

    def raise_for_status(self):
        pass

    def close(self):
        pass


def _fake_post(url, headers=None, json=None, timeout=None, stream=False):
    import requests
    if stream:
        raise requests.exceptions.ConnectionError("no streaming in tests")
    system = json["messages"][0]["content"]
    if "memory engine" in system:
        CALLS.append("fold")
        content = FOLD_REPLY["value"]
    elif "line editor" in system:
        CALLS.append("polish")
        content = '{"edits": []}'
    else:
        CALLS.append("reply")
        content = "She looks up.\n\n\"Hey.\"\n\n«he's back»\n\n[[sprite: ame_happy]]"
    return _Resp({"choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                            "prompt_tokens_details": {"cached_tokens": 80}}})


import requests  # noqa: E402
requests.post = _fake_post

import memory  # noqa: E402
memory.embedder_is_cached = lambda: True
import consolidator  # noqa: E402
import database as db  # noqa: E402
import main  # noqa: E402
import prompting  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

BASE = "http://127.0.0.1:8000"


class MemoryEngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, base_url=BASE, client=("127.0.0.1", 50000))
        cls.client.__enter__()
        db.set_settings(llm_provider="deepseek", deepseek_api_key="sk-test-123456789",
                        deepseek_model="deepseek-v4-pro", language="en",
                        onboarding_done=1, summary_level="high")
        db.set_profile(user_name="Kai")

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def chat(self, text):
        r = self.client.post("/chat", json={"message": text})
        self.assertEqual(r.status_code, 200, r.text)

    def test_1_window_folds_without_gaps(self):
        for i in range(12):
            self.chat(f"message {i}")
        self.assertIn("fold", CALLS)
        covered = set()
        for r in db.get_summaries_overview()["summaries"]:
            covered |= set(range(r["range_start"], r["range_end"] + 1))
        start = db.get_window_start()
        with db.db_ctx() as conn:
            ids = [r["id"] for r in conn.execute("SELECT id FROM messages WHERE id <= ?", (start,))]
        self.assertEqual([i for i in ids if i not in covered], [],
                         "a message left the window without being summarized")
        self.assertLessEqual(len(consolidator.window_rows()), 14)

    def test_2_memory_block_in_system_prompt(self):
        messages, _ = prompting.build_messages("do you remember Akihabara?")
        system = messages[0]["content"]
        self.assertIn("MEMORY", system)
        self.assertIn("Akihabara", system)
        self.assertIn("How she is doing inside", system)

    def test_3_prefix_is_append_only_between_folds(self):
        consolidator.consolidate(force=True, wait=True)    # leave the window short
        start = db.get_window_start()
        m1, _ = prompting.build_messages("one")
        self.chat("one")
        if db.get_window_start() != start:
            self.skipTest("a fold happened between the two turns")
        m2, _ = prompting.build_messages("two")
        # Everything but the last (per-turn) message of the first request is
        # repeated byte for byte at the start of the second one.
        self.assertEqual(m1[:-1], m2[:len(m1) - 1])

    def test_4_broken_json_still_folds(self):
        FOLD_REPLY["value"] = ('{"summary": "He said "hi" and they ate.", '
                               '"story_so_far": "They live together.", "her_state": "ok", "operations": [}')
        try:
            self.chat("a")
            start = db.get_window_start()
            consolidator.consolidate(force=True, keep=0, wait=True)
            self.assertGreater(db.get_window_start(), start)
        finally:
            FOLD_REPLY["value"] = json.dumps({"summary": "fine", "story_so_far": "fine",
                                              "her_state": "fine", "operations": []})

    def test_5_network_error_keeps_the_window(self):
        for i in range(4):
            self.chat(f"more {i}")
        start = db.get_window_start()
        original = consolidator.call_llm
        consolidator.call_llm = lambda *a, **k: (_ for _ in ()).throw(main.HTTPException(503, "offline"))
        try:
            consolidator.consolidate(force=True, wait=True)
        finally:
            consolidator.call_llm = original
        self.assertEqual(db.get_window_start(), start)

    def test_6_time_apart_reaches_her(self):
        with db.db_ctx() as conn:
            conn.execute("UPDATE messages SET ts = ts - 3 * 86400")
        messages, _ = prompting.build_messages("I'm back")
        self.assertIn("3 days since she last heard from Kai", messages[-1]["content"])

    def test_7_api_keys_never_reach_the_browser(self):
        s = self.client.get("/settings").json()
        self.assertNotIn("sk-test", json.dumps(s))

    def test_8_browser_guard(self):
        c = self.client
        self.assertEqual(c.post("/recalibrate", headers={"origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(c.post("/recalibrate", headers={"sec-fetch-site": "cross-site"}).status_code, 403)
        self.assertEqual(c.get("/settings", headers={"host": "evil.example:8000"}).status_code, 403)
        self.assertEqual(c.get("/summaries").status_code, 200)
        self.assertEqual(c.post("/resummarize", headers={"origin": BASE}).status_code, 200)

    def test_9_upload_checks_content(self):
        r = self.client.post("/upload_image", files={"file": ("x.png", b"<html>not an image</html>", "image/png")})
        self.assertEqual(r.status_code, 400)


class EngineV2Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.init_db()
        consolidator.init()

    def test_no_regex_reactions_and_few_notes(self):
        counts = []
        for _ in range(40):
            msgs, _ = prompting.build_messages("whatever happens, I'll always love you")
            last = msgs[-1]["content"]
            direction = last[last.index("<direction>"):last.index("</direction>")]
            self.assertNotIn("reads as", direction)
            counts.append(sum(1 for l in direction.splitlines() if l.startswith("- ")))
        self.assertLessEqual(sum(counts) / len(counts), 7.0)

    def test_editor_off_by_default_on_new_installs(self):
        self.assertEqual(db.get_settings().get("polish_speech"), 0)


class LanguageCheckTest(unittest.TestCase):
    def test_english_narration_in_a_spanish_reply_is_caught(self):
        import enforcers
        mixed = ("She was still blinking the sleep from her eyes when he offered her that "
                 "other plan, and for a second she just looked at him, not annoyed, not pleased.\n\n"
                 "—Tú y tus planes... ¿Y quién te dijo que me gustan las hamburguesas?")
        spanish = ("Todavía está parpadeando cuando él le propone ese otro plan, y por un segundo "
                   "solo se le queda mirando, ni molesta ni contenta.\n\n—Tú y tus planes...")
        self.assertTrue(enforcers._detect_language_leak(mixed, "es-pe"))
        self.assertFalse(enforcers._detect_language_leak(spanish, "es-pe"))


if __name__ == "__main__":
    unittest.main(verbosity=2)


class LlmClientTest(unittest.TestCase):
    """The provider client: retries, timeouts, encoding, helper-model fallback."""

    @classmethod
    def setUpClass(cls):
        db.init_db()
        consolidator.init()
        db.set_settings(llm_provider="deepseek", deepseek_api_key="sk-test-123456789",
                        deepseek_model="deepseek-v4-pro")

    def setUp(self):
        import llm
        self.llm = llm
        self.sent = []
        self._orig_sleep = llm.time.sleep
        llm.time.sleep = lambda s: None

    def tearDown(self):
        self.llm.time.sleep = self._orig_sleep
        requests.post = _fake_post

    def test_read_timeout_is_not_retried(self):
        def post(url, headers=None, json=None, timeout=None, stream=False):
            self.sent.append(json["model"])
            raise requests.exceptions.ReadTimeout("slow")
        requests.post = post
        with self.assertRaises(main.HTTPException) as cm:
            self.llm.call_llm([{"role": "user", "content": "hi"}])
        self.assertEqual(cm.exception.status_code, 504)
        self.assertEqual(len(self.sent), 1)          # one request, never billed twice

    def test_helper_model_rejected_falls_back_to_main(self):
        class Bad(_Resp):
            status_code = 400
            text = '{"error":{"message":"Model Not Exist"}}'

        def post(url, headers=None, json=None, timeout=None, stream=False):
            self.sent.append(json["model"])
            if json["model"] == "deepseek-v4-flash":
                return Bad({})
            return _Resp({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                          "usage": {}})
        requests.post = post
        out = self.llm.call_llm([{"role": "user", "content": "hi"}], model="deepseek-v4-flash",
                                reasoning=None)
        self.assertEqual(out, "ok")
        self.assertEqual(self.sent, ["deepseek-v4-flash", "deepseek-v4-pro"])

    def test_retry_after_decimal_and_capped(self):
        class R:
            headers = {"retry-after": "1.5"}
        self.assertEqual(self.llm._retry_after(R, 1), 1.5)
        R.headers = {"retry-after": "9999"}
        self.assertEqual(self.llm._retry_after(R, 1), 30.0)
        R.headers = {"retry-after": "soon"}
        self.assertEqual(self.llm._retry_after(R, 2), 2)

    def test_stream_without_charset_keeps_accents(self):
        text = "—¡Ay, ya llegaste! qué rico «no lo arruines»"

        class S:
            status_code = 200
            encoding = "ISO-8859-1"        # what requests guesses for text/* without charset

            def iter_lines(self, chunk_size=1, decode_unicode=False):
                for i in range(0, len(text), 5):
                    line = "data: " + json.dumps(
                        {"choices": [{"delta": {"content": text[i:i + 5]}}]}, ensure_ascii=False)
                    raw = line.encode("utf-8")
                    yield raw.decode(self.encoding) if decode_unicode else raw
                yield "data: [DONE]"

            def close(self):
                pass
        requests.post = lambda *a, **k: S()
        out = "".join(t for kind, t in self.llm.stream_llm([{"role": "user", "content": "x"}])
                      if kind == "delta")
        self.assertEqual(out, text)


class OnboardingProfileTest(unittest.TestCase):
    def test_wizard_saves_likes_dislikes_birthday(self):
        db.init_db()
        with TestClient(main.app, base_url=BASE, client=("127.0.0.1", 50000)) as c:
            body = {"language": "es-pe", "user_name": "Alex", "user_gender": "male",
                    "user_bio": "enfermero", "user_likes": "anime, dibujar",
                    "user_dislikes": "el ruido", "user_birthday": "07-24",
                    "llm_provider": "deepseek", "deepseek_api_key": "sk-test-123456789"}
            self.assertEqual(c.post("/onboarding", json=body).status_code, 200)
            p = db.get_profile()
            self.assertEqual((p["user_likes"], p["user_dislikes"], p["user_birthday"]),
                             ("anime, dibujar", "el ruido", "07-24"))
            body["user_birthday"] = "1989-07"          # anything but MM-DD is dropped
            c.post("/onboarding", json=body)
            self.assertEqual(db.get_profile()["user_birthday"], "")


class FontsTest(unittest.TestCase):
    def test_bundled_fonts_are_served(self):
        db.init_db()
        with TestClient(main.app, base_url=BASE, client=("127.0.0.1", 50000)) as c:
            for f in ("inter-latin-wght-normal.woff2", "dotgothic16-latin-400-normal.woff2"):
                r = c.get(f"/fonts/{f}")
                self.assertEqual(r.status_code, 200, f)
                self.assertGreater(len(r.content), 1000)


class StoryCapTest(unittest.TestCase):
    """A story over its cap used to lose its END (the newest events), so it
    froze. Now it's shortened, or the oldest part goes."""

    def setUp(self):
        db.init_db()
        db.set_settings(llm_provider="deepseek", deepseek_api_key="sk-test-123456789",
                        language="es-pe")

    def tearDown(self):
        requests.post = _fake_post

    def _post_returning(self, text):
        def post(url, headers=None, json=None, timeout=None, stream=False):
            return _Resp({"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                          "usage": {}})
        return post

    def test_newest_events_survive_when_shortening_fails(self):
        requests.post = self._post_returning("no")          # useless answer
        old = "Se conocieron por Dinder. " + "Pasó algo viejo. " * 200
        story = consolidator._fit_story(old + "Ahora son novios.", "es-pe")
        self.assertLessEqual(len(story), consolidator.STORY_CAP)
        self.assertTrue(story.startswith("Se conocieron por Dinder."))
        self.assertTrue(story.endswith("Ahora son novios."))

    def test_shortened_by_the_model(self):
        short = "Se conocieron por Dinder. " * 10 + "Ahora son novios y celebran Navidad el 24."
        requests.post = self._post_returning(short)
        story = consolidator._fit_story("x. " * 2000, "es-pe")
        self.assertEqual(story, short)

    def test_repair_rebuilds_once_from_all_chapters(self):
        with db.db_ctx() as conn:
            conn.execute("DELETE FROM summaries")
        db.save_summary(1, 10, "Se conocieron por Dinder.")
        db.save_summary(11, 20, "Él le pidió que fuera su novia y ella aceptó.")
        db.set_story_rev(0)
        seen = {}

        def post(url, headers=None, json=None, timeout=None, stream=False):
            seen["text"] = json["messages"][1]["content"]
            return _Resp({"choices": [{"message": {"content": "Historia nueva. " * 20},
                                       "finish_reason": "stop"}], "usage": {}})
        requests.post = post
        self.assertTrue(consolidator.repair_story())
        self.assertIn("novia", seen["text"])
        self.assertEqual(db.get_story_so_far(), ("Historia nueva. " * 20).strip())
        self.assertEqual(db.get_story_rev(), 1)
        seen.clear()
        self.assertTrue(consolidator.repair_story())         # only once
        self.assertEqual(seen, {})


class CondenseTest(unittest.TestCase):
    """Condensing a full memory file used to be cut at max_tokens every
    time, and the cut part was the newest facts."""

    def setUp(self):
        import living_memory
        self.lm = living_memory
        db.init_db()
        db.set_settings(llm_provider="deepseek", deepseek_api_key="sk-test-123456789")
        living_memory.init()
        self.entry = {"slug": living_memory.ALWAYS_ENTRY, "name": "Ame and the user", "keys": []}
        old = [f"Hecho viejo número {i}, con bastante detalle para ocupar espacio en el archivo." for i in range(60)]
        new = ["Al principio ella dijo que no tenía novio.", "Él le pidió que fuera su novia y ella aceptó."]
        living_memory._write_entry(dict(self.entry, facts=old + new))

    def tearDown(self):
        requests.post = _fake_post

    def _facts(self):
        return self.lm.entries()[self.lm.ALWAYS_ENTRY]["facts"]

    def _reply(self, content, finish="stop"):
        def post(url, headers=None, json=None, timeout=None, stream=False):
            return _Resp({"choices": [{"message": {"content": content}, "finish_reason": finish}],
                          "usage": {}})
        return post

    def test_cut_off_answer_is_never_written(self):
        requests.post = self._reply("- Hecho viejo resumido\n- Otro\n- Y otro que se cor", "length")
        self.lm._condense_if_needed("es-pe")
        facts = self._facts()
        self.assertEqual(facts[-1], "Él le pidió que fuera su novia y ella aceptó.")
        self.assertNotIn("Y otro que se cor", facts)
        self.assertTrue(self.lm._fits(facts))

    def test_newest_kept_word_for_word(self):
        requests.post = self._reply("- Se conocieron por Dinder.\n- Viven juntos en Tokio.\n- Él cocina.")
        self.lm._condense_if_needed("es-pe")
        facts = self._facts()
        self.assertEqual(facts[:3], ["Se conocieron por Dinder.", "Viven juntos en Tokio.", "Él cocina."])
        self.assertEqual(facts[-1], "Él le pidió que fuera su novia y ella aceptó.")
        self.assertEqual(len(facts), 3 + self.lm.KEEP_NEWEST)
