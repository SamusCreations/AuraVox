"""Artifacts: files the assistant writes when the user asks for one.

When the user explicitly asks for a file ("make me an .html", "save it as
a .py", "write it to a .txt"), the assistant calls save_artifact instead of
pasting the content in the chat. The file goes to:

- the artifacts folder (Shared settings → Plugins → Folder library;
  default Documents\\AuraVox), always allowed, or
- a folder of the library the user is working in, when they say so (with
  that folder's permission level, like change_files).

Each saved file is listed in config/artifacts.json (id → path, owner) and
shown in the chat as a card with a preview (GET /api/artifacts/<id>:
web pages run sandboxed, see config_ui).
"""
import json
import os
import re
import secrets
import threading
import time

from app import paths
from app.skills import folders

NAME = "artifacts"
MIN_ROLE = "user"

SAVE = "save_artifact"
INDEX_JSON = os.path.join(paths.CONFIG_DIR, "artifacts.json")
ID_RE = re.compile(r"^a[0-9a-f]{12}$")
MAX_CHARS = 2_000_000
MAX_INDEX = 2000
_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_lock = threading.Lock()


def _index() -> list:
    try:
        with open(INDEX_JSON, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    return [a for a in (data.get("artifacts") if isinstance(data, dict) else None) or []
            if isinstance(a, dict) and ID_RE.match(str(a.get("id") or ""))]


def _remember(entry: dict) -> None:
    with _lock:
        items = [a for a in _index() if a["path"] != entry["path"]] + [entry]
        os.makedirs(os.path.dirname(INDEX_JSON), exist_ok=True)
        tmp = INDEX_JSON + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"artifacts": items[-MAX_INDEX:]}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, INDEX_JSON)


def get(aid: str, owner: str, admin: bool = False):
    """The artifact's entry if it exists and `owner` may see it."""
    a = next((x for x in _index() if x["id"] == aid), None)
    if not a or not (admin or a.get("owner") == owner) or not os.path.isfile(a["path"]):
        return None
    return a


def context(ctx) -> str:
    if ctx.guest:
        return ""
    return ("FILES (ARTIFACTS): only when the user explicitly asks for a file (an .html page, a .py script, a .txt, "
            ".md, .csv, .json, .svg…), write it with save_artifact instead of pasting it in the chat; then say in "
            "one line what it is (the page shows the file with a preview). If they didn't ask for a file, answer "
            "in the chat as usual. It's saved in the artifacts folder unless they name a library folder to work in.")


def tools(ctx) -> list:
    if ctx.guest:
        return []
    writable = [f["label"] for f in folders._usable(ctx) if f["access"] != "read"]
    where = (" Or a library folder the user says they are working in: " + ", ".join(writable) + "."
             if writable else "")
    return [{"type": "function", "function": {
        "name": SAVE,
        "description": ("Save a file the user explicitly asked for (code, web page, text, data…) and show it to them "
                        "with a preview. Overwrites a file with the same name in the same place."),
        "parameters": {"type": "object", "properties": {
            "filename": {"type": "string", "description": "Name with extension, e.g. calculadora.html, script.py, notas.txt"},
            "content": {"type": "string", "description": "The whole content of the file."},
            "folder": {"type": "string", "description": "Optional. Empty = the artifacts folder." + where},
        }, "required": ["filename", "content"]}}}]


def call(name: str, args: dict, ctx):
    if name != SAVE:
        return None
    if ctx.guest:
        return "Not allowed for the guest."
    fname = _BAD_NAME.sub("_", os.path.basename(str(args.get("filename") or "").strip())).strip(". ")[:120]
    if not fname or "." not in fname:
        return "Could not do it: give a file name with its extension."
    content = args.get("content")
    content = "" if content is None else str(content)
    if len(content) > MAX_CHARS:
        return "Could not do it: the content is too long."
    target = str(args.get("folder") or "").strip()
    if target:
        try:
            folder, base = folders._resolve(ctx, target)
        except PermissionError as e:
            return f"Not allowed: {e} is outside the folders the user shared."
        except ValueError as e:
            return f"Could not do it: {e}"
        if folder["access"] == "read":
            return f"Not allowed: {folder['label']} is read-only."
        full = os.path.join(base, fname)
        shown = folders._shown(folder, full)
        action = "overwrite_file" if os.path.exists(full) else "create_file"
        if folders._needs_ok(folder, action) and not folders._ask(ctx, folder, action, shown, content[:400]):
            return f"The user did not allow saving {shown}. Don't retry unless they ask."
    else:
        base = folders.settings()["artifacts_dir"]
        full = os.path.join(base, fname)
        shown = full
    try:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".auravox-tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        os.replace(tmp, full)
    except OSError as e:
        return f"Could not save it: {e}"
    entry = {"id": "a" + secrets.token_hex(6), "path": full, "name": fname, "owner": ctx.owner,
             "assistant": ctx.assistant, "size": len(content.encode("utf-8")), "at": int(time.time())}
    old = next((a for a in _index() if a["path"] == full), None)
    if old:
        entry["id"] = old["id"]  # same file, same card link
    _remember(entry)
    try:
        from app.webui.server_log import log

        log("artifacts", f"{ctx.assistant or 'assistant'} saved {full} ({entry['size']} bytes)")
    except Exception:  # noqa: BLE001
        pass
    ctx.emit({"type": "artifact", "id": entry["id"], "name": fname, "size": entry["size"], "where": shown,
              "ext": fname.rsplit(".", 1)[-1].lower()})
    return f"Saved: {shown}. The user sees it in the chat with a preview; don't paste the content again."
