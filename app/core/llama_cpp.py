"""llama.cpp (llama-server) as the local LLM engine, an alternative to Ollama.

Ollama stays the model manager: models are listed, pulled, updated and
deleted with Ollama as always, and llama-server runs the very same GGUF
files Ollama downloaded (the paths come from ``/api/show``'s Modelfile,
including the vision projector). Only inference changes: with the engine
set to llama.cpp, every local ``/api/chat`` / ``/api/generate`` request that
goes through :func:`app.core.llm_remote.post` is answered by llama-server
(OpenAI-compatible API) instead, so assistants keep their ``base_model``
names and nothing else in AuraVox needs to know which engine answered.
Embeddings (``/api/embed``) stay on Ollama: the stored vectors were made
there.

llama-server runs in router mode (one process that loads/unloads models on
demand, like Ollama) with a generated presets file: one section per
installed Ollama model, and the tuning AuraVox already asks of Ollama
(flash attention, q8_0 KV cache, 2 parallel slots, 2 models at most).

Settings: config/llm_backend.json (engine, port, context per slot, slots,
KV cache type, extra arguments). Binaries: downloaded from the official
GitHub releases (ggml-org/llama.cpp) into cache/llama.cpp/<build>/.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import zipfile

import requests

from app import paths
from app.core import context_window

SETTINGS_JSON = os.path.join(paths.CONFIG_DIR, "llm_backend.json")
INSTALL_DIR = os.path.join(paths.ROOT, "cache", "llama.cpp")
LOG_FILE = os.path.join(paths.LOGS_DIR, "llama_server.log")
OLLAMA = "http://127.0.0.1:11434"
RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=15"
ENGINES = ("ollama", "llamacpp")
KV_TYPES = ("f16", "q8_0", "q4_0")
DEFAULTS = {
    "engine": "ollama",
    "port": 11435,
    "ctx": 16384,       # tokens per slot (Ollama: OLLAMA_CONTEXT_LENGTH / num_ctx)
    "parallel": 2,      # slots per model (Ollama: OLLAMA_NUM_PARALLEL)
    "models_max": 2,    # models loaded at once (Ollama: OLLAMA_MAX_LOADED_MODELS)
    "kv_type": "q8_0",  # Ollama: OLLAMA_KV_CACHE_TYPE
    "extra_args": "",   # appended to every model instance, e.g. "--swa-full"
    "draft": True,      # speculative decoding with the model's draft (MTP) head when Ollama has one
}
_lock = threading.RLock()
_state = {"proc": None, "preset_sig": None, "failed_at": 0.0, "error": None, "files": {}, "checked_at": 0.0,
          "sig": None}
_files_cache = {}  # (name, digest) → (model, projector) or None
_install = {"state": "idle", "done": 0, "total": 0, "build": None, "error": None}


def log(text: str, level: str = "info") -> None:
    try:
        from app.webui import server_log

        server_log.log("llama.cpp", text, level)
    except Exception:  # noqa: BLE001 — outside the web UI (scripts)
        print(f"[llama.cpp] {text}")


# ── Settings ──────────────────────────────────────────────────────────

def settings() -> dict:
    try:
        with open(SETTINGS_JSON, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    out = dict(DEFAULTS)
    if isinstance(data, dict):
        out.update({k: v for k, v in data.items() if k in DEFAULTS})
    return out


def save_settings(changes: dict) -> dict:
    cur = settings()
    new = dict(cur)
    for k, v in (changes or {}).items():
        if k not in DEFAULTS:
            continue
        if k == "engine" and v not in ENGINES:
            raise ValueError("invalid engine")
        if k == "kv_type" and v not in KV_TYPES:
            raise ValueError("invalid KV cache type")
        if k in ("port", "ctx", "parallel", "models_max"):
            v = int(v)
            lo, hi = {"port": (1024, 65535), "ctx": (2048, 262144), "parallel": (1, 8), "models_max": (1, 8)}[k]
            if not lo <= v <= hi:
                raise ValueError(f"{k} out of range")
        if k == "draft":
            v = bool(v)
        if k == "extra_args":
            v = str(v or "").strip()[:500]
            shlex.split(v, posix=False)  # must parse
        new[k] = v
    os.makedirs(os.path.dirname(SETTINGS_JSON), exist_ok=True)
    with open(SETTINGS_JSON, "w", encoding="utf-8") as f:
        json.dump(new, f, indent=2)
    restart = any(new[k] != cur[k] for k in ("port", "ctx", "parallel", "models_max", "kv_type", "extra_args", "draft"))
    if restart or (cur["engine"] == "llamacpp" and new["engine"] != "llamacpp"):
        stop()
    return new


def active() -> bool:
    """Is llama.cpp the engine for local models?"""
    return settings()["engine"] == "llamacpp"


def base_url() -> str:
    return f"http://127.0.0.1:{settings()['port']}"


# ── Binaries ──────────────────────────────────────────────────────────

def installed_builds() -> list:
    try:
        names = os.listdir(INSTALL_DIR)
    except OSError:
        return []
    builds = [n for n in names if re.fullmatch(r"b\d+", n) and os.path.isfile(os.path.join(INSTALL_DIR, n, "llama-server.exe"))]
    return sorted(builds, key=lambda b: int(b[1:]))


def server_exe():
    builds = installed_builds()
    return os.path.join(INSTALL_DIR, builds[-1], "llama-server.exe") if builds else None


def installed_build():
    builds = installed_builds()
    return builds[-1] if builds else None


def _cuda_major():
    """CUDA version the NVIDIA driver supports (13, 12…), or None without one."""
    try:
        out = subprocess.run(["nvidia-smi"], capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"CUDA (?:UMD )?Version:\s*(\d+)\.(\d+)", out)
    return int(m.group(1)) if m else None


def _pick_assets(assets: list, tag: str):
    """(main zip, CUDA runtime zip or None) for this PC: CUDA 13 or 12 for
    an NVIDIA GPU (whichever the driver supports), Vulkan otherwise."""
    by_name = {a["name"]: a for a in assets}
    cuda = _cuda_major()
    tries = []
    if cuda:
        found = sorted({m.group(1) for n in by_name for m in [re.match(rf"llama-{tag}-bin-win-cuda-([\d.]+)-x64\.zip$", n)] if m},
                       key=lambda v: [int(x) for x in v.split(".")], reverse=True)
        tries += [v for v in found if int(v.split(".")[0]) <= cuda]
    for v in tries:
        main = by_name.get(f"llama-{tag}-bin-win-cuda-{v}-x64.zip")
        rt = by_name.get(f"cudart-llama-bin-win-cuda-{v}-x64.zip")
        if main and rt:
            return main, rt
    main = by_name.get(f"llama-{tag}-bin-win-vulkan-x64.zip") or by_name.get(f"llama-{tag}-bin-win-cpu-x64.zip")
    return main, None


def latest_release():
    """Newest build release (bNNNN) with Windows binaries. The release GitHub
    marks as "latest" is a versioned one (v1.x) that carries no binaries."""
    rels = requests.get(RELEASES_API, timeout=20, headers={"Accept": "application/vnd.github+json"}).json()
    for rel in rels if isinstance(rels, list) else []:
        tag = rel.get("tag_name") or ""
        if rel.get("draft") or not re.fullmatch(r"b\d+", tag):  # the b-builds are marked "pre-release"
            continue
        main, rt = _pick_assets(rel.get("assets") or [], tag)
        if main:
            return tag, main, rt
    raise RuntimeError("no llama.cpp build with Windows binaries found on GitHub")


def install_status() -> dict:
    with _lock:
        return dict(_install)


def install(background: bool = True) -> dict:
    """Downloads the latest official llama.cpp build into cache/llama.cpp."""
    with _lock:
        if _install["state"] == "running":
            return dict(_install)
        _install.update(state="running", done=0, total=0, build=None, error=None)
    if background:
        threading.Thread(target=_install_worker, name="llamacpp-install", daemon=True).start()
    else:
        _install_worker()
    return install_status()


def _download(url: str, dest: str) -> None:
    with requests.get(url, stream=True, timeout=(15, 120)) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
                with _lock:
                    _install["done"] += len(chunk)


def _install_worker() -> None:
    tmp = None
    try:
        tag, main, rt = latest_release()
        with _lock:
            _install.update(build=tag, total=main["size"] + (rt["size"] if rt else 0))
        target = os.path.join(INSTALL_DIR, tag)
        tmp = os.path.join(INSTALL_DIR, f"_{tag}.part")
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        log(f"downloading {main['name']}" + (f" + {rt['name']}" if rt else ""))
        for asset in [a for a in (main, rt) if a]:
            z = os.path.join(tmp, asset["name"])
            _download(asset["browser_download_url"], z)
            with zipfile.ZipFile(z) as zf:
                zf.extractall(tmp)
            os.remove(z)
        if not os.path.isfile(os.path.join(tmp, "llama-server.exe")):
            raise RuntimeError("llama-server.exe not found in the download")
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
        os.replace(tmp, target)
        tmp = None
        # Older builds are removed once nothing runs them.
        for old in installed_builds()[:-1]:
            if not running():
                shutil.rmtree(os.path.join(INSTALL_DIR, old), ignore_errors=True)
        with _lock:
            _install.update(state="done")
        log(f"installed llama.cpp {tag}")
    except Exception as e:  # noqa: BLE001
        with _lock:
            _install.update(state="error", error=str(e)[:300])
        log(f"install failed: {e}", "error")
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def version() -> dict:
    """Installed build and the latest one published (None if unknown)."""
    latest = None
    try:
        latest = latest_release()[0]
    except (requests.exceptions.RequestException, ValueError, RuntimeError):
        pass
    return {"installed": installed_build(), "latest": latest}


# ── Ollama models → GGUF files ────────────────────────────────────────

def _draft_blob(model_path: str):
    """Ollama's speculative-decoding "draft" layer (e.g. Gemma 4's MTP
    head, a small gemma4-assistant GGUF) of the model whose weights are
    `model_path`, found in Ollama's manifests (/api/show doesn't list it)."""
    blobs = os.path.dirname(model_path)
    digest = os.path.basename(model_path).replace("sha256-", "sha256:")
    root = os.path.join(os.path.dirname(blobs), "manifests")
    for folder, _, names in os.walk(root):
        for n in names:
            try:
                with open(os.path.join(folder, n), encoding="utf-8") as f:
                    man = json.load(f)
            except (OSError, ValueError):
                continue
            layers = man.get("layers") or [] if isinstance(man, dict) else []
            if not any(l.get("digest") == digest and l.get("mediaType") == "application/vnd.ollama.image.model"
                       for l in layers):
                continue
            for l in layers:
                if l.get("mediaType") == "application/vnd.ollama.image.draft":
                    p = os.path.join(blobs, l["digest"].replace(":", "-"))
                    if os.path.isfile(p):
                        return p
            return None
    return None


def model_files(name: str):
    """{model, mmproj, draft, draft_n}: the GGUF files Ollama stores for
    `name` (vision projector and speculative-decoding draft when it has
    them), or None if it can't run on llama.cpp (embedding-only…)."""
    try:
        data = requests.post(f"{OLLAMA}/api/show", json={"model": name}, timeout=8).json()
    except (requests.exceptions.RequestException, ValueError):
        return None
    if "embedding" in (data.get("capabilities") or []):
        return None
    files = [p.strip() for p in re.findall(r"^FROM\s+(.+)$", data.get("modelfile") or "", re.M)]
    files = [p for p in files if os.path.isfile(p)]
    if not files:
        return None
    proj = files[1] if len(files) > 1 and data.get("projector_info") else None
    m = re.search(r"^draft_num_predict\s+(\d+)", data.get("parameters") or "", re.M)
    return {"model": files[0], "mmproj": proj, "draft": _draft_blob(files[0]), "draft_n": int(m.group(1)) if m else 3}


def _ollama_models() -> list:
    """[(name, digest)] of the models installed in Ollama (None if it doesn't answer)."""
    try:
        tags = requests.get(f"{OLLAMA}/api/tags", timeout=4).json().get("models") or []
    except (requests.exceptions.RequestException, ValueError):
        return None
    return [(m.get("name") or m.get("model"), m.get("digest", "")) for m in tags if m.get("name") or m.get("model")]


def runnable(name: str) -> bool:
    """Can llama.cpp run this Ollama model? (after ensure_running)"""
    return name in _state["files"]


def _preset_path() -> str:
    return os.path.join(paths.CONFIG_DIR, "llama_server_models.ini")


def _write_preset() -> str:
    """Writes the presets file (one section per Ollama model) and returns a
    signature of its content. Ollama is asked at most every 15 s."""
    if _state["sig"] and time.time() - _state["checked_at"] < 15:
        return _state["sig"]
    s = settings()
    lines = ["version = 1", "", "[*]",
             f"c = {s['ctx'] * s['parallel']}", f"np = {s['parallel']}",
             "ngl = 999", "fa = on", f"ctk = {s['kv_type']}", f"ctv = {s['kv_type']}", "jinja = true",
             # AuraVox always sends think: false; with a budget of 0 a thought
             # the model starts anyway is closed at once (as Ollama does).
             "reasoning-budget = 0", ""]
    files = {}
    installed = _ollama_models()
    if installed is None:  # Ollama not answering: keep what we had
        installed = [(n, d) for (n, d) in _files_cache if n in _state["files"]]
    for name, digest in installed:
        if (name, digest) not in _files_cache:
            _files_cache[(name, digest)] = model_files(name)
        got = _files_cache[(name, digest)]
        if not got:
            continue
        files[name] = got
        lines += [f"[{name}]", f"model = {got['model']}"]
        if got["mmproj"]:
            lines.append(f"mmproj = {got['mmproj']}")
        ctx = context_window.model_ctx(name, s["ctx"])
        if ctx and ctx != s["ctx"]:
            lines.append(f"c = {ctx * s['parallel']}")  # its assistants' context (see context_window)
        if got["draft"] and s["draft"]:
            # Multi-token prediction with the model's own draft head, as Ollama
            # does: ~130 → ~180 tokens/s with Gemma 4 E4B (RTX 4080 SUPER).
            lines += [f"model-draft = {got['draft']}", "spec-type = draft-mtp", "ngld = 999",
                      f"spec-draft-n-max = {got['draft_n']}"]
        lines.append("")
    text = "\n".join(lines)
    path = _preset_path()
    try:
        with open(path, encoding="utf-8") as f:
            same = f.read() == text
    except OSError:
        same = False
    if not same:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    _state["files"] = files
    _state.update(sig=f"{text}|{s['extra_args']}", checked_at=time.time())
    return _state["sig"]


# ── Router process ────────────────────────────────────────────────────

def running() -> bool:
    try:
        return requests.get(f"{base_url()}/health", timeout=1.5).status_code == 200
    except requests.exceptions.RequestException:
        return False


def _pid_file() -> str:
    return os.path.join(INSTALL_DIR, f"router-{settings()['port']}.pid")


def ensure_running(wait: float = 60):
    """Starts llama-server (router mode) if it isn't answering, with the
    current presets. Returns None when ready, or the error text."""
    with _lock:
        sig = _write_preset()
        if running():
            if _state["preset_sig"] not in (None, sig):
                # A model was added/removed in Ollama: the router rereads the presets.
                try:
                    requests.get(f"{base_url()}/models?reload=1", timeout=10)
                except requests.exceptions.RequestException:
                    pass
            _state["preset_sig"] = sig
            return None
        if time.time() - _state["failed_at"] < 20:
            return _state["error"]
        exe = server_exe()
        if not exe:
            return "llama.cpp is not installed"
        s = settings()
        args = [exe, "--models-preset", _preset_path(), "--models-max", str(s["models_max"]),
                "--host", "127.0.0.1", "--port", str(s["port"]), "--no-webui"]
        if s["extra_args"]:
            args += [a.strip('"') for a in shlex.split(s["extra_args"], posix=False)]
        os.makedirs(paths.LOGS_DIR, exist_ok=True)
        logf = open(LOG_FILE, "a", encoding="utf-8", errors="replace")
        logf.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} {' '.join(args)}\n")
        logf.flush()
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            proc = subprocess.Popen(args, cwd=os.path.dirname(exe), stdout=logf, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, creationflags=flags)
        except OSError as e:
            _state.update(failed_at=time.time(), error=str(e))
            return str(e)
        finally:
            logf.close()
        _state["proc"] = proc
        try:
            with open(_pid_file(), "w") as f:
                f.write(str(proc.pid))
        except OSError:
            pass
        t0 = time.time()
        while time.time() - t0 < wait:
            if proc.poll() is not None:
                err = f"llama-server exited with code {proc.returncode} (see logs/llama_server.log)"
                _state.update(failed_at=time.time(), error=err)
                log(err, "error")
                return err
            if running():
                _state.update(preset_sig=sig, error=None)
                log(f"llama-server {installed_build()} ready on port {s['port']} "
                     f"({len(_state['files'])} models, ctx {s['ctx']} × {s['parallel']} slots, KV {s['kv_type']})")
                return None
            time.sleep(0.25)
        err = "llama-server did not answer in time"
        _state.update(failed_at=time.time(), error=err)
        return err


def stop() -> None:
    """Stops the router (and with it every loaded model)."""
    with _lock:
        pid = None
        proc = _state.get("proc")
        if proc and proc.poll() is None:
            pid = proc.pid
        else:
            try:
                with open(_pid_file()) as f:
                    pid = int(f.read().strip() or 0)
            except (OSError, ValueError):
                pid = None
        if pid:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            os.remove(_pid_file())
        except OSError:
            pass
        _state.update(proc=None, preset_sig=None)


def models() -> list:
    """Router's model list ([] when it isn't running)."""
    try:
        return requests.get(f"{base_url()}/models", timeout=4).json().get("data") or []
    except (requests.exceptions.RequestException, ValueError):
        return []


def loaded() -> list:
    return [m.get("id") for m in models() if (m.get("status") or {}).get("value") in ("loaded", "loading")]


def load(name: str) -> bool:
    if ensure_running():
        return False
    try:
        r = requests.post(f"{base_url()}/models/load", json={"model": name}, timeout=300)
    except requests.exceptions.RequestException:
        return False
    if r.status_code >= 400:
        return False
    # /models/load answers at once; wait until it's really loaded.
    t0 = time.time()
    while time.time() - t0 < 120:
        st = next(((m.get("status") or {}) for m in models() if m.get("id") == name), {})
        if st.get("value") == "loaded":
            return True
        if st.get("failed") or st.get("value") == "unloaded" and time.time() - t0 > 2:
            return False
        time.sleep(0.3)
    return False


def unload(name: str) -> bool:
    if not running():
        return True
    try:
        return requests.post(f"{base_url()}/models/unload", json={"model": name}, timeout=30).status_code < 400
    except requests.exceptions.RequestException:
        return False


def status() -> dict:
    s = settings()
    st = install_status()
    return {
        "engine": s["engine"],
        "settings": s,
        "installed": installed_build(),
        "install": st,
        "running": running(),
        "error": _state.get("error"),
        "loaded": loaded() if s["engine"] == "llamacpp" else [],
        "log": LOG_FILE,
    }


# ── Requests (called from llm_remote.post) ────────────────────────────

def timings_to_ollama(timings: dict) -> dict:
    if not timings:
        return {}
    return {
        "prompt_eval_count": timings.get("prompt_n") or 0,
        "prompt_eval_duration": int((timings.get("prompt_ms") or 0) * 1e6),
        "eval_count": timings.get("predicted_n") or 0,
        "eval_duration": int((timings.get("predicted_ms") or 0) * 1e6),
        "cache_n": timings.get("cache_n") or 0,
    }


def provider() -> dict:
    return {"id": "llamacpp", "name": "llama.cpp", "kind": "openai", "base_url": f"{base_url()}/v1"}


# Reasoning tokens per effort level (-1 = no limit).
THINK_BUDGETS = {"low": 1024, "medium": 4096, "high": -1}


def tweak_request(body: dict, req: dict) -> dict:
    """Ollama-only options mapped to llama-server's."""
    opts = body.get("options") or {}
    if "top_k" in opts:
        req["top_k"] = opts["top_k"]
    if opts.get("seed") is not None:
        req["seed"] = opts["seed"]
    # Ollama's "think": thinking models (Gemma 4, Qwen 3…) think unless told not to.
    # AuraVox never asks for it; the server also runs with reasoning-budget 0
    # because Gemma 4 sometimes starts a thought channel on its own.
    think = body.get("think")
    req["chat_template_kwargs"] = {"enable_thinking": bool(think)}
    if think:
        # The assistant's effort: a per-request budget over the server's 0
        # (both names: newer builds read reasoning_budget_tokens).
        budget = THINK_BUDGETS.get(think if isinstance(think, str) else "high", -1)
        req["reasoning_budget_tokens"] = req["thinking_budget_tokens"] = budget
    req["cache_prompt"] = True
    msgs = req.get("messages") or []
    if isinstance(body.get("format"), dict) and msgs and msgs[-1].get("role") == "system":
        # llama-server enforces the schema with a grammar: no need for the
        # schema note llm_remote adds for other providers.
        req["messages"] = msgs[:-1]
    # (llama-server rejects tools together with a JSON schema, so structured
    # requests go without them, as with the other OpenAI-compatible servers.)
    return req
