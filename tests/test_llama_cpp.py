"""llama.cpp engine plumbing (no GPU, no Ollama, no network): settings,
the draft (MTP) layer lookup in Ollama's manifests, the Ollama → llama-server
request mapping and the timings mapped back.
Run: python -m unittest tests.test_llama_cpp (from the AuraVox folder).

Uses a temporary config folder (AURAVOX_CONFIG), never the real one.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="auravox-test-")
os.environ["AURAVOX_CONFIG"] = TMP
sys.path.insert(0, ROOT)

from app.core import llama_cpp, llm_remote  # noqa: E402


class LlamaCppTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(TMP, ignore_errors=True)

    def test_settings_default_and_validation(self):
        self.assertEqual(llama_cpp.settings()["engine"], "ollama")
        self.assertFalse(llama_cpp.active())
        with self.assertRaises(ValueError):
            llama_cpp.save_settings({"engine": "vllm"})
        with self.assertRaises(ValueError):
            llama_cpp.save_settings({"parallel": 99})
        s = llama_cpp.save_settings({"engine": "llamacpp", "ctx": 8192, "port": 11499})
        self.assertEqual((s["engine"], s["ctx"], s["port"]), ("llamacpp", 8192, 11499))
        self.assertTrue(llama_cpp.active())
        llama_cpp.save_settings({"engine": "ollama", "ctx": 16384, "port": 11435})

    def test_draft_blob_from_manifest(self):
        models = os.path.join(TMP, "models")
        blobs = os.path.join(models, "blobs")
        man_dir = os.path.join(models, "manifests", "registry.ollama.ai", "library", "gemma4")
        os.makedirs(blobs)
        os.makedirs(man_dir)
        for d in ("aaa", "bbb", "ccc"):
            open(os.path.join(blobs, f"sha256-{d}"), "wb").close()
        with open(os.path.join(man_dir, "E4B"), "w", encoding="utf-8") as f:
            json.dump({"layers": [{"mediaType": "application/vnd.ollama.image.model", "digest": "sha256:aaa"},
                                  {"mediaType": "application/vnd.ollama.image.projector", "digest": "sha256:bbb"},
                                  {"mediaType": "application/vnd.ollama.image.draft", "digest": "sha256:ccc"}]}, f)
        self.assertEqual(llama_cpp._draft_blob(os.path.join(blobs, "sha256-aaa")), os.path.join(blobs, "sha256-ccc"))
        self.assertIsNone(llama_cpp._draft_blob(os.path.join(blobs, "sha256-bbb")))

    def test_request_mapping(self):
        schema = {"type": "object", "properties": {"a": {"type": "boolean"}}}
        body = {"model": "gemma4:E4B", "think": False, "messages": [{"role": "user", "content": "hola"}],
                "format": schema, "tools": [{"type": "function", "function": {"name": "x", "parameters": {}}}],
                "options": {"temperature": 0, "top_k": 40, "num_predict": 50}}
        url, req = llm_remote._openai_request(llama_cpp.provider(), "gemma4:E4B", body)
        req = llama_cpp.tweak_request(body, req)
        self.assertTrue(url.endswith("/v1/chat/completions"))
        self.assertEqual(req["top_k"], 40)
        self.assertEqual(req["max_tokens"], 50)
        self.assertEqual(req["chat_template_kwargs"], {"enable_thinking": False})
        self.assertTrue(req["cache_prompt"])
        self.assertNotIn("tools", req)  # llama-server rejects tools + JSON schema together
        self.assertEqual(req["messages"][-1]["role"], "user")  # no schema note: the grammar enforces it
        self.assertEqual(req["response_format"]["json_schema"]["schema"], schema)

    def test_timings_and_final_shape(self):
        t = {"prompt_n": 300, "prompt_ms": 20.0, "predicted_n": 40, "predicted_ms": 220.0, "cache_n": 3700}
        out = llm_remote._final("hola", [], 40, 0, None, "llama.cpp", t)
        self.assertEqual(out["engine"], "llama.cpp")
        self.assertFalse(out["remote"])
        self.assertEqual(out["prompt_eval_count"], 300)
        self.assertEqual(out["prompt_eval_duration"], 20_000_000)
        self.assertEqual(out["eval_count"], 40)

    def test_ollama_urls_only(self):
        self.assertTrue(llm_remote._is_ollama_llm("http://127.0.0.1:11434/api/chat"))
        self.assertTrue(llm_remote._is_ollama_llm("http://127.0.0.1:11434/api/generate"))
        self.assertFalse(llm_remote._is_ollama_llm("http://127.0.0.1:11434/api/embed"))


if __name__ == "__main__":
    unittest.main()
