"""Folder library (permissions, paths, changes) and voice services by API
(settings, voice codes, requests mocked: no network, no keys used).
Run: python tests/test_folders_voice_api.py (from the AuraVox folder).

Uses a temporary config folder (AURAVOX_CONFIG), never the real one.
"""
import io
import os
import shutil
import sys
import tempfile
import threading
import unittest
import wave
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="auravox-test-")
os.environ["AURAVOX_CONFIG"] = os.path.join(TMP, "config")
os.makedirs(os.environ["AURAVOX_CONFIG"])
sys.path.insert(0, ROOT)

from app.core import skills, voice_api  # noqa: E402
from app.skills import folders  # noqa: E402

LIB = os.path.join(TMP, "lib")


def ctx(role="admin", emit=None, cfg=None):
    return skills.Ctx(profile="p00000001", role=role, owner="p00000001", assistant="bella", cfg=cfg or {}, emit=emit)


class FoldersTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(TMP, ignore_errors=True)

    def setUp(self):
        shutil.rmtree(LIB, ignore_errors=True)
        for sub in ("docs", "open", "edit", "full"):
            os.makedirs(os.path.join(LIB, sub))
        with open(os.path.join(LIB, "docs", "notes.txt"), "w", encoding="utf-8") as f:
            f.write("line one\nfactura 2026\nline three\n")
        folders.save([
            {"path": os.path.join(LIB, "docs"), "label": "Docs", "access": "read", "roles": "user"},
            {"path": os.path.join(LIB, "open"), "label": "Open", "access": "ask", "roles": "admin"},
            {"path": os.path.join(LIB, "edit"), "label": "Edit", "access": "edit", "roles": "admin"},
            {"path": os.path.join(LIB, "full"), "label": "Full", "access": "full", "roles": "admin"},
        ])
        folders._grants.clear()

    def test_save_rejects_missing_and_config(self):
        with self.assertRaises(FileNotFoundError):
            folders.save([{"path": os.path.join(LIB, "nope")}])
        with self.assertRaises(PermissionError):
            folders.save([{"path": os.environ["AURAVOX_CONFIG"]}])

    def test_roles_and_assistant_switch(self):
        self.assertEqual([f["label"] for f in folders._usable(ctx("user"))], ["Docs"])
        self.assertEqual(folders._usable(ctx("guest")), [])
        self.assertEqual(folders._usable(ctx(cfg={"folder_access": False})), [])
        self.assertEqual(len(folders._usable(ctx())), 4)
        names = [t["function"]["name"] for t in folders.tools(ctx("user"))]
        self.assertNotIn(folders.CHANGE, names)  # only a read-only folder

    def test_paths_stay_inside(self):
        c = ctx()
        self.assertIn("Not allowed", folders.call(folders.READ, {"path": os.path.join(LIB, "docs", "..", "..")}, c))
        self.assertIn("Not allowed", folders.call(folders.READ, {"path": "C:\\Windows\\win.ini"}, c))
        self.assertIn("factura", folders.call(folders.READ, {"path": "Docs/notes.txt"}, c))

    def test_list_and_search(self):
        c = ctx()
        self.assertIn("notes.txt", folders.call(folders.LIST, {"path": "Docs"}, c))
        out = folders.call(folders.SEARCH, {"path": "Docs", "text": "FACTURA"}, c)
        self.assertIn("line 2", out)

    def test_read_only_and_ask_without_page(self):
        c = ctx()
        self.assertIn("read-only", folders.call(folders.CHANGE, {"action": "create_file", "path": "Docs/x.txt"}, c))
        out = folders.call(folders.CHANGE, {"action": "create_file", "path": "Open/x.txt", "content": "hi"}, c)
        self.assertIn("did not allow", out)
        self.assertFalse(os.path.exists(os.path.join(LIB, "open", "x.txt")))

    def test_ask_with_page_answer(self):
        events = []

        def emit(ev):
            events.append(ev)
            if ev["type"] == "permission":
                threading.Thread(target=folders.answer, args=(ev["id"], "p00000001", True)).start()

        out = folders.call(folders.CHANGE, {"action": "create_file", "path": "Open/x.txt", "content": "hi"}, ctx(emit=emit))
        self.assertTrue(out.startswith("Done"), out)
        self.assertEqual(events[0]["path"], os.path.join("Open", "x.txt"))
        self.assertTrue(any(e["type"] == "permission_done" and e["allow"] for e in events))
        self.assertFalse(folders.answer("unknown", "p00000001", True))

    def test_edit_level(self):
        c = ctx()
        self.assertTrue(folders.call(folders.CHANGE, {"action": "create_file", "path": "Edit/a.txt", "content": "hola mundo"}, c).startswith("Done"))
        self.assertTrue(folders.call(folders.CHANGE, {"action": "edit_file", "path": "Edit/a.txt", "old_text": "mundo",
                                                      "new_text": "AuraVox"}, c).startswith("Done"))
        with open(os.path.join(LIB, "edit", "a.txt"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "hola AuraVox")
        # moving asks at the "edit" level: no page → not allowed
        self.assertIn("did not allow", folders.call(folders.CHANGE, {"action": "move", "path": "Edit/a.txt",
                                                                    "destination": "Edit/b.txt"}, c))

    def test_full_level_move_copy(self):
        c = ctx()
        folders.call(folders.CHANGE, {"action": "create_file", "path": "Full/a.txt", "content": "x"}, c)
        self.assertTrue(folders.call(folders.CHANGE, {"action": "move", "path": "Full/a.txt", "destination": "Full/b.txt"}, c).startswith("Done"))
        self.assertTrue(folders.call(folders.CHANGE, {"action": "copy", "path": "Full/b.txt", "destination": "Edit"}, c).startswith("Done"))
        self.assertTrue(os.path.isfile(os.path.join(LIB, "edit", "b.txt")))
        self.assertIn("Not allowed", folders.call(folders.CHANGE, {"action": "delete", "path": "Full"}, c))


def _wav(seconds=0.1, rate=16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\0\0" * int(rate * seconds))
    return buf.getvalue()


class _Resp:
    def __init__(self, content=b"", data=None, status=200):
        self.content, self._data, self.status_code, self.text = content, data, status, ""

    def json(self):
        return self._data


class VoiceApiTest(unittest.TestCase):
    def setUp(self):
        voice_api.save([
            {"id": "oa", "name": "OpenAI", "kind": "openai", "tts_model": "gpt-4o-mini-tts",
             "stt_model": "gpt-4o-transcribe", "voices": [{"id": "coral"}], "api_key": "sk-test"},
            {"id": "el", "name": "Eleven", "kind": "elevenlabs", "tts_model": "eleven_flash_v2_5", "stt_model": "scribe_v2",
             "voices": [{"id": "AbC123xyz", "name": "Ana"}], "api_key": "xi-test"},
        ], stt="el")

    def test_state_hides_keys(self):
        st = voice_api.state()
        self.assertTrue(all(p["has_key"] for p in st["providers"]))
        self.assertNotIn("sk-test", str(st))
        self.assertEqual(voice_api.stt_provider()["id"], "el")

    def test_codes(self):
        from app.core.assistant_common import is_valid_voice, normalize_voice

        self.assertEqual(normalize_voice("API:EL:AbC123xyz"), "api:el:AbC123xyz")
        self.assertTrue(is_valid_voice("api:el:AbC123xyz"))
        self.assertFalse(is_valid_voice("api:el:nope"))
        self.assertEqual(normalize_voice("m5"), "M5")

    def test_openai_tts(self):
        with mock.patch.object(voice_api.requests, "post", return_value=_Resp(_wav())) as post:
            data = voice_api.synthesize("api:oa:coral", "hola", 1.0, "es")
        self.assertEqual(data[:4], b"RIFF")
        self.assertEqual(post.call_args.kwargs["json"]["voice"], "coral")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer sk-test")

    def test_elevenlabs_tts_wraps_pcm(self):
        with mock.patch.object(voice_api.requests, "post", return_value=_Resp(b"\0\0" * 2400)) as post:
            data = voice_api.synthesize("api:el:AbC123xyz", "hola", 1.0, "es")
        with wave.open(io.BytesIO(data)) as w:
            self.assertEqual(w.getframerate(), voice_api.PCM_RATE)
        self.assertIn("/v1/text-to-speech/AbC123xyz", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["json"]["language_code"], "es")

    def test_transcribe_language(self):
        with mock.patch.object(voice_api.requests, "post",
                               return_value=_Resp(data={"text": "hola qué tal", "language_code": "spa"})):
            self.assertEqual(voice_api.transcribe(_wav(), ["es", "en"]), ("hola qué tal", "es"))
        with mock.patch.object(voice_api.requests, "post", return_value=_Resp(data={"text": "hi"})):
            self.assertEqual(voice_api.transcribe(_wav(), ["en"], p=voice_api.get_provider("oa"))[1], "en")

    def test_error_message(self):
        with mock.patch.object(voice_api.requests, "post", return_value=_Resp(data={"detail": {"message": "bad key"}}, status=401)):
            with self.assertRaises(voice_api.VoiceApiError) as e:
                voice_api.synthesize("api:oa:coral", "hola")
        self.assertIn("bad key", str(e.exception))


if __name__ == "__main__":
    unittest.main()
