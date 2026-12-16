"""Commands (permissions, PowerShell/cmd, time limit) and artifacts (where
they are saved, index, owner) plus the effort mapping. No GPU, no Ollama.
Run: python tests/test_commands_artifacts.py (from the AuraVox folder).

Uses a temporary config folder (AURAVOX_CONFIG), never the real one.
"""
import os
import shutil
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="auravox-test-")
os.environ["AURAVOX_CONFIG"] = os.path.join(TMP, "config")
os.makedirs(os.environ["AURAVOX_CONFIG"])
sys.path.insert(0, ROOT)

from app.core import skills  # noqa: E402
from app.skills import artifacts, commands, folders  # noqa: E402

LIB = os.path.join(TMP, "lib")


def ctx(role="admin", emit=None):
    return skills.Ctx(profile="p00000001", role=role, owner="p00000001", assistant="bella", cfg={}, emit=emit)


def approve(events):
    def emit(ev):
        events.append(ev)
        if ev["type"] == "permission":
            threading.Thread(target=folders.answer, args=(ev["id"], "p00000001", True)).start()
    return emit


class CommandsTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(TMP, ignore_errors=True)

    def setUp(self):
        shutil.rmtree(LIB, ignore_errors=True)
        for sub in ("ro", "ask", "full"):
            os.makedirs(os.path.join(LIB, sub))
        folders.save([
            {"path": os.path.join(LIB, "ro"), "label": "RO", "access": "read", "roles": "admin"},
            {"path": os.path.join(LIB, "ask"), "label": "Ask", "access": "ask", "roles": "admin"},
            {"path": os.path.join(LIB, "full"), "label": "Full", "access": "full", "roles": "admin"},
        ])
        folders._grants.clear()

    def test_off_by_default(self):
        folders.save_settings({"commands": "off"})
        self.assertEqual(commands.tools(ctx()), [])
        self.assertEqual(commands.tools(ctx("user")), [])  # admin only (MIN_ROLE) — and off anyway

    def test_auto_runs_only_in_full(self):
        folders.save_settings({"commands": "auto"})
        out = commands.call(commands.RUN, {"command": "Write-Output hola; (Get-Location).Path", "folder": "Full"}, ctx())
        self.assertIn("Exit code 0", out)
        self.assertIn("hola", out)
        self.assertIn(os.path.join(LIB, "full"), out)
        self.assertIn("did not allow", commands.call(commands.RUN, {"command": "echo x", "folder": "Ask"}, ctx()))
        self.assertIn("read-only", commands.call(commands.RUN, {"command": "echo x", "folder": "RO"}, ctx()))

    def test_ask_mode_and_cmd_shell(self):
        folders.save_settings({"commands": "ask"})
        events = []
        out = commands.call(commands.RUN, {"command": "echo hola & exit /b 3", "shell": "cmd", "folder": "Full"},
                            ctx(emit=approve(events)))
        self.assertIn("Exit code 3", out)
        self.assertIn("hola", out)
        perm = next(e for e in events if e["type"] == "permission")
        self.assertEqual(perm["action"], "run_command")
        self.assertIn("cmd> echo hola", perm["detail"])
        self.assertTrue(any(e["type"] == "command" and e["exit"] == 3 for e in events))

    def test_time_limit(self):
        folders.save_settings({"commands": "auto"})
        out = commands.call(commands.RUN, {"command": "Start-Sleep -Seconds 30", "folder": "Full", "timeout_seconds": 5}, ctx())
        self.assertIn("Stopped after 5 s", out)


class ArtifactsTest(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(LIB, ignore_errors=True)
        os.makedirs(os.path.join(LIB, "work"))
        folders.save([{"path": os.path.join(LIB, "work"), "label": "Work", "access": "edit", "roles": "admin"}])
        folders.save_settings({"artifacts_dir": os.path.join(TMP, "arts")})

    def test_default_folder_and_index(self):
        events = []
        out = artifacts.call(artifacts.SAVE, {"filename": "hola.html", "content": "<h1>hola</h1>"}, ctx(emit=events.append))
        self.assertIn("Saved", out)
        path = os.path.join(TMP, "arts", "hola.html")
        self.assertTrue(os.path.isfile(path))
        ev = next(e for e in events if e["type"] == "artifact")
        self.assertEqual(artifacts.get(ev["id"], "p00000001")["path"], path)
        self.assertIsNone(artifacts.get(ev["id"], "p99999999"))
        self.assertIsNotNone(artifacts.get(ev["id"], "p99999999", admin=True))
        # same file again: same id
        events2 = []
        artifacts.call(artifacts.SAVE, {"filename": "hola.html", "content": "<h1>2</h1>"}, ctx(emit=events2.append))
        self.assertEqual(events2[-1]["id"], ev["id"])

    def test_library_folder_and_names(self):
        out = artifacts.call(artifacts.SAVE, {"filename": "../../x.py", "content": "print(1)", "folder": "Work"}, ctx())
        self.assertIn("Saved", out)
        self.assertTrue(os.path.isfile(os.path.join(LIB, "work", "x.py")))
        self.assertIn("extension", artifacts.call(artifacts.SAVE, {"filename": "sin", "content": "x"}, ctx()))
        self.assertIn("Not allowed", artifacts.call(artifacts.SAVE, {"filename": "a.txt", "content": "x",
                                                                     "folder": "C:/Windows"}, ctx()))
        self.assertEqual(artifacts.tools(ctx("guest")), [])


class EffortTest(unittest.TestCase):
    def test_llama_budget(self):
        from app.core import llama_cpp

        req = llama_cpp.tweak_request({"think": "low"}, {"messages": []})
        self.assertTrue(req["chat_template_kwargs"]["enable_thinking"])
        self.assertEqual(req["reasoning_budget_tokens"], 1024)
        req = llama_cpp.tweak_request({"think": False}, {"messages": []})
        self.assertNotIn("reasoning_budget_tokens", req)

    def test_openai_reasoning_effort(self):
        from app.core import llm_remote

        _url, req = llm_remote._openai_request({"base_url": "http://x"}, "o4", {"think": "high", "messages": []})
        self.assertEqual(req["reasoning_effort"], "high")
        _url, req = llm_remote._openai_request({"base_url": "http://x"}, "o4", {"think": False, "messages": []})
        self.assertNotIn("reasoning_effort", req)


if __name__ == "__main__":
    unittest.main()
