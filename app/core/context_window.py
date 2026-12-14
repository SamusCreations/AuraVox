"""Context window (tokens the model keeps in mind) per assistant.

Each assistant may set `context` in assistants.yaml (0 = the engine's
default). The engine holds ONE context size per loaded model, so a model
runs with the largest value among the assistants that use it (an
assistant left at 0 counts as the default). Sending different sizes for
the same model would make Ollama reload it on every request.

- Ollama: `options.num_ctx` on every local request for that model
  (llm_remote.post calls apply()); without any assistant setting it,
  nothing is sent and Ollama uses OLLAMA_CONTEXT_LENGTH (or its 4096).
- llama.cpp: the model's section in the presets file gets
  `c = context x parallel slots` (llama_cpp._write_preset).
"""
import os
import threading

MIN_CTX = 2048
MAX_CTX = 262144
OLLAMA_DEFAULT = 4096  # Ollama's own default when OLLAMA_CONTEXT_LENGTH is unset

_lock = threading.Lock()
_cache = {"key": None, "models": {}}  # read again when assistants.yaml changes


def clean(value) -> int:
    """0 (engine default) or a size between MIN_CTX and MAX_CTX."""
    try:
        v = int(float(value or 0))
    except (TypeError, ValueError):
        return 0
    return 0 if v <= 0 else max(MIN_CTX, min(MAX_CTX, v))


def ollama_default() -> int:
    try:
        return int(os.environ.get("OLLAMA_CONTEXT_LENGTH") or OLLAMA_DEFAULT)
    except ValueError:
        return OLLAMA_DEFAULT


def default_ctx() -> int:
    """Context a model gets when no assistant sets one, in the active engine."""
    from app.core import llama_cpp

    return llama_cpp.settings()["ctx"] if llama_cpp.active() else ollama_default()


def _per_model(default: int) -> dict:
    """{model: size} for the models where some assistant sets `context`."""
    key = (_yaml_mtime(), default)
    with _lock:
        if _cache.get("key") == key:
            return _cache["models"]
    try:
        from app.core import config_store

        assistants = config_store.load_state()["assistants"]
    except Exception:  # noqa: BLE001 — a broken assistants.yaml must not break requests
        assistants = []
    sizes, configured = {}, set()
    for a in assistants:
        model = a.get("base_model")
        if not model:
            continue
        ctx = clean(a.get("context"))
        if ctx:
            configured.add(model)
        sizes[model] = max(sizes.get(model, 0), ctx or default)
    models = {m: sizes[m] for m in configured}
    with _lock:
        _cache.update(key=key, models=models)
    return models


def _yaml_mtime() -> float:
    from app import paths

    try:
        return os.path.getmtime(paths.ASSISTANTS_YAML)
    except OSError:
        return 0.0


def model_ctx(model: str, default: int = None):
    """Size set for `model` through its assistants, or None (engine default)."""
    return _per_model(default if default is not None else default_ctx()).get(model)


def effective(model: str) -> int:
    """Context `model` runs with in the active engine."""
    default = default_ctx()
    return model_ctx(model, default) or default


def apply(body: dict) -> dict:
    """Adds options.num_ctx to a local Ollama request when the model's
    assistants set a context (so every request for it agrees)."""
    model = body.get("model") if isinstance(body, dict) else None
    if not model:
        return body
    ctx = model_ctx(model, ollama_default())
    if ctx and not (body.get("options") or {}).get("num_ctx"):
        body["options"] = {**(body.get("options") or {}), "num_ctx": ctx}
    return body
