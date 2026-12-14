"""Per-assistant context and startup settings (no GPU, no Ollama, no
registry writes): context sizes per model, the num_ctx added to requests,
the llama.cpp preset, the chat's saved context reading and startup.json.
Run: python tests/test_startup_context.py (from the AuraVox folder).

Uses a temporary config folder (AURAVOX_CONFIG), never the real one.
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="auravox-test-")
os.environ["AURAVOX_CONFIG"] = TMP
os.environ["OLLAMA_CONTEXT_LENGTH"] = "16384"
sys.path.insert(0, ROOT)

from app.core import context_window, startup_settings  # noqa: E402
from app.webui import chat_store  # noqa: E402

ASSISTANTS = [
    {"name": "bella", "base_model": "gemma4:E4B", "context": 32768},
    {"name": "chepe", "base_model": "gemma4:E4B", "context": 0},
    {"name": "claudio", "base_model": "other:7b", "context": 0},
]


class ContextTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(TMP, ignore_errors=True)

    def setUp(self):
        context_window._cache["key"] = None
        self.state = mock.patch("app.core.config_store.load_state", return_value={"assistants": ASSISTANTS})
        self.state.start()

    def tearDown(self):
        self.state.stop()

    def test_clean(self):
        self.assertEqual(context_window.clean(0), 0)
        self.assertEqual(context_window.clean("abc"), 0)
        self.assertEqual(context_window.clean(100), context_window.MIN_CTX)
        self.assertEqual(context_window.clean(10 ** 9), context_window.MAX_CTX)

    def test_largest_per_model(self):
        self.assertEqual(context_window.model_ctx("gemma4:E4B", 16384), 32768)
        self.assertIsNone(context_window.model_ctx("other:7b", 16384))  # nobody set it: engine default
        self.assertEqual(context_window.effective("other:7b"), 16384)

    def test_apply_adds_num_ctx_only_when_set(self):
        body = context_window.apply({"model": "gemma4:E4B", "messages": [], "options": {"temperature": 0}})
        self.assertEqual(body["options"], {"temperature": 0, "num_ctx": 32768})
        self.assertNotIn("options", context_window.apply({"model": "other:7b", "messages": []}))

    def test_llama_preset_section_gets_c(self):
        from app.core import llama_cpp

        files = {"model": "C:/m.gguf", "mmproj": None, "draft": None, "draft_n": 0}
        with mock.patch.object(llama_cpp, "_ollama_models", return_value=[("gemma4:E4B", "d1"), ("other:7b", "d2")]), \
                mock.patch.object(llama_cpp, "model_files", return_value=files):
            llama_cpp._state["sig"] = None
            llama_cpp._files_cache.clear()
            llama_cpp._write_preset()
        with open(llama_cpp._preset_path(), encoding="utf-8") as f:
            text = f.read()
        s = llama_cpp.settings()
        gemma, other = text.split("[gemma4:E4B]")[1].split("[other:7b]")
        self.assertIn(f"c = {32768 * s['parallel']}", gemma)
        self.assertNotIn("c = ", other)


class ChatContextTest(unittest.TestCase):
    def test_saved_reading(self):
        out = chat_store._trim({"messages": [{"role": "user", "text": "hola"}],
                                "context": {"used": "1200", "limit": 16384, "model": "gemma4:E4B", "engine": "ollama"}})
        self.assertEqual(out["context"]["used"], 1200)
        self.assertEqual(out["context"]["limit"], 16384)
        self.assertIsNone(chat_store._trim({"context": {"used": 0}})["context"])
        self.assertIsNone(chat_store._trim({"context": "x"})["context"])


class StartupTest(unittest.TestCase):
    def test_defaults_nothing_preloaded(self):
        self.assertEqual(startup_settings.settings(), {"preload": "", "preload_voice": True})

    def test_save_validates_and_follows_renames(self):
        with self.assertRaises(ValueError):
            startup_settings.save({"preload": "nadie"}, ["bella"])
        startup_settings.save({"preload": "BELLA", "preload_voice": False}, ["bella"])
        self.assertEqual(startup_settings.settings(), {"preload": "bella", "preload_voice": False})
        startup_settings.rename_assistant("bella", "luna")
        self.assertEqual(startup_settings.settings()["preload"], "luna")
        startup_settings.forget_assistant("luna")
        self.assertEqual(startup_settings.settings()["preload"], "")

    def test_autostart_command(self):
        cmd = startup_settings.autostart_command()
        self.assertIn("/min", cmd)
        self.assertIn("--no-browser", cmd)
        self.assertTrue(cmd.rstrip().endswith('AuraVox.bat" --no-browser'))


if __name__ == "__main__":
    unittest.main()
