"""Folder library: folders of this PC the assistants can read and change.

The administrator picks the folders (Shared settings → Plugins and tools →
Folders), shared by every assistant, each with an access level, like the
permission modes of a coding agent:

- "read": list, read and search only.
- "ask": also change files, but every change waits for the user's OK in
  the page (a card with Allow / Deny).
- "edit": create and edit files without asking; moving, renaming and
  deleting still ask.
- "full": everything without asking (deleting sends to the Recycle Bin).

Each folder also says who may use it: "admin" (only administrator
profiles) or "user" (any profile; never the guest). An assistant can be
left out with `folder_access: false` in assistants.yaml.

Paths are checked after resolving links and "..": nothing outside the
chosen folders, and never AuraVox's own config folder (keys, PINs).
Stored in config/folders.json.
"""
import fnmatch
import json
import os
import re
import secrets
import shutil
import threading
import time

from app import paths

NAME = "folders"
MIN_ROLE = "user"

FOLDERS_JSON = os.path.join(paths.CONFIG_DIR, "folders.json")
LEVELS = ("read", "ask", "edit", "full")
ROLES = ("admin", "user")
ID_RE = re.compile(r"^f[0-9a-f]{6}$")
MAX_FOLDERS = 30
READ_CHARS = 30_000
READ_MAX_BYTES = 40_000_000
WRITE_MAX_CHARS = 2_000_000
LIST_MAX = 300
SEARCH_MAX_FILES = 20_000
SEARCH_MAX_RESULTS = 60
SEARCH_FILE_BYTES = 2_000_000
APPROVAL_SECONDS = 180
GRANT_SECONDS = 30 * 60

LIST, READ, SEARCH, CHANGE = "list_folder", "read_file", "search_files", "change_files"
ACTIONS = ("create_file", "overwrite_file", "append_file", "edit_file", "create_folder", "move", "copy", "delete")
# What each action needs: "edit" level does these without asking.
_EDIT_ACTIONS = {"create_file", "overwrite_file", "append_file", "edit_file", "create_folder", "copy"}
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "$RECYCLE.BIN", "System Volume Information"}

_lock = threading.RLock()
_pending = {}   # id → {"event", "allow", "owner", "info"}
_grants = {}    # (owner, folder id) → until (allow changes without asking)


# ── The library ────────────────────────────────────────────────────────

def _read_json() -> dict:
    try:
        with open(FOLDERS_JSON, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(changes: dict) -> None:
    with _lock:
        data = {**_read_json(), **changes}
        os.makedirs(os.path.dirname(FOLDERS_JSON), exist_ok=True)
        tmp = FOLDERS_JSON + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, FOLDERS_JSON)


# Commands (app/skills/commands.py): "off" (default), "ask" (every command
# waits for the user's OK) or "auto" (no asking in "full" folders; the rest ask).
COMMAND_MODES = ("off", "ask", "auto")


def default_artifacts_dir() -> str:
    return os.path.join(os.path.expanduser("~"), "Documents", "AuraVox")


def settings() -> dict:
    """Commands mode and the folder where artifacts are saved (app/skills/artifacts.py)."""
    data = _read_json()
    mode = data.get("commands") if data.get("commands") in COMMAND_MODES else "off"
    art = data.get("artifacts_dir") if isinstance(data.get("artifacts_dir"), str) and data.get("artifacts_dir") else ""
    return {"commands": mode, "artifacts_dir": art or default_artifacts_dir(), "artifacts_default": not art}


def save_settings(changes: dict) -> dict:
    out = {}
    if "commands" in changes:
        if changes["commands"] not in COMMAND_MODES:
            raise ValueError(f"invalid commands mode: {changes['commands']!r}")
        out["commands"] = changes["commands"]
    if "artifacts_dir" in changes:
        raw = os.path.expandvars(os.path.expanduser(str(changes["artifacts_dir"] or "").strip().strip('"')))
        if raw:
            if not os.path.isabs(raw):
                raise ValueError(f"not a full path: {raw}")
            full = os.path.realpath(os.path.abspath(raw))
            if _blocked(_real(full)):
                raise PermissionError(full)
            os.makedirs(full, exist_ok=True)
            raw = full
        out["artifacts_dir"] = raw
    if out:
        _write_json(out)
    return settings()


def load() -> list:
    out = []
    for x in _read_json().get("folders") or []:
        if (isinstance(x, dict) and ID_RE.match(str(x.get("id") or "")) and x.get("access") in LEVELS
                and x.get("roles") in ROLES and isinstance(x.get("path"), str)):
            out.append(x)
    return out


def _real(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _inside(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # another drive
        return False


def _blocked(real: str) -> bool:
    """AuraVox's own config (keys, PIN hashes, sessions) is never reachable."""
    return _inside(real, _real(paths.CONFIG_DIR))


def save(folders: list) -> list:
    """Replaces the library. Each: id (new ones without), path, label,
    access, roles. The folder must exist."""
    if not isinstance(folders, list) or len(folders) > MAX_FOLDERS:
        raise ValueError("too many folders")
    clean, seen_ids, seen_paths = [], set(), set()
    for x in folders:
        if not isinstance(x, dict):
            raise ValueError("invalid folder")
        raw = os.path.expandvars(os.path.expanduser(str(x.get("path") or "").strip().strip('"')))
        if not raw or not os.path.isabs(raw):
            raise ValueError(f"not a full path: {raw or '(empty)'}")
        if not os.path.isdir(raw):
            raise FileNotFoundError(raw)
        full = os.path.realpath(os.path.abspath(raw))
        if _blocked(_real(full)):
            raise PermissionError(full)
        if _real(full) in seen_paths:
            continue
        fid = str(x.get("id") or "")
        if not ID_RE.match(fid) or fid in seen_ids:
            fid = "f" + secrets.token_hex(3)
        access = x.get("access") if x.get("access") in LEVELS else "read"
        roles = x.get("roles") if x.get("roles") in ROLES else "admin"
        label = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "", str(x.get("label") or "").strip())[:40]
        label = label or os.path.basename(full.rstrip("\\/")) or full
        seen_ids.add(fid)
        seen_paths.add(_real(full))
        clean.append({"id": fid, "path": full, "label": label, "access": access, "roles": roles})
    labels = [c["label"].lower() for c in clean]
    for c in clean:  # labels name folders for the model: keep them unique
        if labels.count(c["label"].lower()) > 1:
            c["label"] = f"{c['label']}-{c['id'][1:4]}"
    _write_json({"folders": clean})
    return clean


def browse(path: str = "") -> dict:
    """Subfolders of `path` for the folder picker (admin only), or the drives."""
    if not path:
        if os.name == "nt":
            import string

            drives = [f"{d}:\\" for d in string.ascii_uppercase if os.path.isdir(f"{d}:\\")]
            home = os.path.expanduser("~")
            return {"path": "", "parent": None, "dirs": [{"name": home, "path": home}]
                    + [{"name": d, "path": d} for d in drives]}
        path = "/"
    full = os.path.realpath(os.path.abspath(path))
    if not os.path.isdir(full):
        raise FileNotFoundError(full)
    dirs = []
    try:
        with os.scandir(full) as it:
            for e in it:
                try:
                    if e.is_dir() and not e.name.startswith(("$", ".")):
                        dirs.append({"name": e.name, "path": os.path.join(full, e.name)})
                except OSError:
                    continue
    except PermissionError:
        pass
    dirs.sort(key=lambda d: d["name"].lower())
    parent = os.path.dirname(full)
    if parent == full:
        parent = ""  # a drive root: back to the list of drives
    return {"path": full, "parent": parent, "dirs": dirs[:500]}


# ── Who can use what ───────────────────────────────────────────────────

def _usable(ctx) -> list:
    if ctx.guest or ctx.role not in ("admin", "user"):
        return []
    if (ctx.cfg or {}).get("folder_access") is False:
        return []
    return [f for f in load() if f["roles"] == "user" or ctx.role == "admin"]


def _resolve(ctx, path: str):
    """(folder, real path) for a path the model gave: absolute, or starting
    with a folder's label ("Documents/notes.txt"). Raises PermissionError
    outside the library."""
    folders = _usable(ctx)
    raw = str(path or "").strip().strip('"').replace("/", os.sep)
    if not raw:
        raise ValueError("empty path")
    if not os.path.isabs(raw):
        head, _, rest = raw.partition(os.sep)
        f = next((x for x in folders if x["label"].lower() == head.lower()), None)
        if f is None and len(folders) == 1:
            f, rest = folders[0], raw
        if f is None:
            raise PermissionError(raw)
        raw = os.path.join(f["path"], rest)
    full = os.path.realpath(os.path.abspath(raw))
    real = os.path.normcase(full)
    if _blocked(real):
        raise PermissionError(full)
    best = None
    for f in folders:
        root = _real(f["path"])
        if _inside(real, root) and (best is None or len(root) > len(_real(best["path"]))):
            best = f
    if best is None:
        raise PermissionError(full)
    return best, full


def _shown(folder: dict, full: str) -> str:
    rel = os.path.relpath(full, folder["path"])
    return folder["label"] if rel == "." else f"{folder['label']}{os.sep}{rel}"


# ── Asking the user ────────────────────────────────────────────────────

def _needs_ok(folder: dict, action: str) -> bool:
    level = folder["access"]
    return level == "ask" or (level == "edit" and action not in _EDIT_ACTIONS)


def _ask(ctx, folder: dict, action: str, shown: str, detail: str, scope: str = "") -> bool:
    """Waits for the user's answer in the page (POST /api/folders/permission).
    No page (hands-free voice from the server) → no. `scope`: what an
    "allow 30 min" covers ("" = file changes, "cmd:" = commands) in that folder."""
    key = (ctx.owner, scope + folder["id"])
    with _lock:
        if _grants.get(key, 0) > time.time():
            return True
    if not getattr(ctx, "interactive", False):
        return False
    rid = secrets.token_hex(8)
    entry = {"event": threading.Event(), "allow": None, "owner": ctx.owner, "folder": scope + folder["id"]}
    with _lock:
        _pending[rid] = entry
    try:
        ctx.emit({"type": "permission", "id": rid, "action": action, "path": shown, "detail": detail[:600],
                  "folder": folder["label"], "access": folder["access"], "seconds": APPROVAL_SECONDS})
        t0 = time.time()
        while not entry["event"].wait(1.0):
            if time.time() - t0 > APPROVAL_SECONDS:
                break
            ctx.emit({"type": "permission_wait", "id": rid})  # notices a closed page
        return bool(entry["allow"])
    finally:
        with _lock:
            _pending.pop(rid, None)
        try:
            ctx.emit({"type": "permission_done", "id": rid, "allow": bool(entry["allow"])})
        except Exception:  # noqa: BLE001 — the page may be gone
            pass


def answer(rid: str, owner: str, allow: bool, remember: bool = False) -> bool:
    """The user's answer to a permission card. `remember`: allow changes in
    that folder without asking for GRANT_SECONDS."""
    with _lock:
        entry = _pending.get(str(rid or ""))
        if not entry or entry["owner"] != owner:
            return False
        entry["allow"] = bool(allow)
        if allow and remember:
            _grants[(owner, entry["folder"])] = time.time() + GRANT_SECONDS
        entry["event"].set()
    return True


# ── Tools ──────────────────────────────────────────────────────────────

def context(ctx) -> str:
    folders = _usable(ctx)
    if not folders:
        return ""
    names = {"read": "read only", "ask": "read; changes need the user's OK",
             "edit": "read and edit; move/delete need the user's OK", "full": "read and change freely"}
    rows = "\n".join(f"- {f['label']}: {f['path']} ({names[f['access']]})" for f in folders)
    return ("FOLDERS OF THIS PC YOU CAN USE (with list_folder, read_file, search_files"
            + (", change_files" if any(f["access"] != "read" for f in folders) else "")
            + "; paths can start with the folder name, e.g. \"" + folders[0]["label"] + "/notes.txt\"):\n" + rows
            + "\nNothing outside them is reachable. When a change needs the user's OK, the page shows them a card "
              "to allow it: just call the tool and tell them if they said no.")


def tools(ctx) -> list:
    folders = _usable(ctx)
    if not folders:
        return []
    path = {"type": "string", "description": "Folder or file: a full path, or starting with a library folder's name."}
    out = [
        {"type": "function", "function": {
            "name": LIST,
            "description": "List what is inside a folder of the user's folder library (names, sizes, dates).",
            "parameters": {"type": "object", "properties": {
                "path": path,
                "pattern": {"type": "string", "description": "Optional name filter, e.g. *.pdf"},
            }, "required": ["path"]}}},
        {"type": "function", "function": {
            "name": READ,
            "description": ("Read a file from the user's folder library: text, code, Word, Excel, PowerPoint, "
                            "OpenDocument, RTF, HTML, EPUB. Long files come in parts: ask for the next lines."),
            "parameters": {"type": "object", "properties": {
                "path": path,
                "start_line": {"type": "integer", "description": "First line to read (1 = start)."},
                "max_lines": {"type": "integer", "description": "How many lines (default 400)."},
            }, "required": ["path"]}}},
        {"type": "function", "function": {
            "name": SEARCH,
            "description": "Find files in a library folder (and its subfolders) by name and/or by text inside them.",
            "parameters": {"type": "object", "properties": {
                "path": path,
                "name": {"type": "string", "description": "Name pattern, e.g. *factura*.pdf"},
                "text": {"type": "string", "description": "Text the file must contain (case-insensitive)."},
            }, "required": ["path"]}}},
    ]
    if any(f["access"] != "read" for f in folders):
        out.append({"type": "function", "function": {
            "name": CHANGE,
            "description": ("Change files in the user's folder library: create, overwrite or append to a text "
                            "file, replace a piece of text in it (edit_file), create a folder, move/rename, copy "
                            "or delete (to the Recycle Bin). Some folders ask the user first."),
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": list(ACTIONS)},
                "path": path,
                "content": {"type": "string", "description": "create_file / overwrite_file / append_file: the text."},
                "old_text": {"type": "string", "description": "edit_file: the exact text to replace (must appear once)."},
                "new_text": {"type": "string", "description": "edit_file: what goes instead."},
                "destination": {"type": "string", "description": "move / copy: the new path."},
            }, "required": ["action", "path"]}}})
    return out


def call(name: str, args: dict, ctx):
    if name not in (LIST, READ, SEARCH, CHANGE):
        return None
    if not _usable(ctx):
        return "No folders are available to you."
    try:
        if name == LIST:
            return _list(ctx, args)
        if name == READ:
            return _read(ctx, args)
        if name == SEARCH:
            return _search(ctx, args)
        return _change(ctx, args)
    except PermissionError as e:
        return f"Not allowed: {e} is outside the folders the user shared (or is protected)."
    except FileNotFoundError as e:
        return f"Not found: {e}"
    except (ValueError, OSError) as e:
        return f"Could not do it: {e}"


def _size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def _list(ctx, args) -> str:
    folder, full = _resolve(ctx, args.get("path"))
    if not os.path.isdir(full):
        raise FileNotFoundError(_shown(folder, full))
    pattern = str(args.get("pattern") or "").strip()
    rows, total = [], 0
    with os.scandir(full) as it:
        entries = sorted(it, key=lambda e: (not e.is_dir(), e.name.lower()))
    for e in entries:
        if pattern and not fnmatch.fnmatch(e.name.lower(), pattern.lower()):
            continue
        total += 1
        if len(rows) >= LIST_MAX:
            continue
        try:
            st = e.stat()
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
            rows.append(f"{e.name}{os.sep}  (folder, {when})" if e.is_dir() else f"{e.name}  ({_size(st.st_size)}, {when})")
        except OSError:
            rows.append(e.name)
    head = f"{_shown(folder, full)} — {total} item(s)" + (f", first {LIST_MAX} shown" if total > LIST_MAX else "")
    return head + ("\n" + "\n".join(rows) if rows else "\n(empty)")


def _read(ctx, args) -> str:
    from app.core import attachments

    folder, full = _resolve(ctx, args.get("path"))
    if os.path.isdir(full):
        return _list(ctx, {"path": full})
    if not os.path.isfile(full):
        raise FileNotFoundError(_shown(folder, full))
    if os.path.getsize(full) > READ_MAX_BYTES:
        raise ValueError(f"the file is too big to read ({_size(os.path.getsize(full))})")
    with open(full, "rb") as f:
        data = f.read()
    try:
        doc = attachments.extract_text(os.path.basename(full), data, limit=10_000_000)
    except attachments.UnsupportedFile as e:
        return f"{_shown(folder, full)}: can't read this kind of file as text ({e})."
    lines = doc["text"].splitlines()
    start = max(1, int(args.get("start_line") or 1))
    count = max(1, min(int(args.get("max_lines") or 400), 2000))
    part = lines[start - 1:start - 1 + count]
    text = "\n".join(part)
    if len(text) > READ_CHARS:
        text = text[:READ_CHARS]
    end = start - 1 + len(part)
    more = f"; lines {start}-{end} of {len(lines)}, ask for start_line {end + 1} to continue" if end < len(lines) else ""
    return f"{_shown(folder, full)} ({doc['format']}{more}):\n{text}"


def _search(ctx, args) -> str:
    folder, full = _resolve(ctx, args.get("path"))
    if not os.path.isdir(full):
        raise FileNotFoundError(_shown(folder, full))
    name = str(args.get("name") or "").strip().lower()
    needle = str(args.get("text") or "").strip().lower()
    if not name and not needle:
        raise ValueError("give a name pattern or a text to find")
    found, seen = [], 0
    for root, dirs, files in os.walk(full):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        if _blocked(os.path.normcase(os.path.realpath(root))):
            dirs[:] = []
            continue
        for fname in files:
            seen += 1
            if seen > SEARCH_MAX_FILES or len(found) >= SEARCH_MAX_RESULTS:
                break
            if name and not fnmatch.fnmatch(fname.lower(), name if any(c in name for c in "*?[") else f"*{name}*"):
                continue
            path = os.path.join(root, fname)
            if needle:
                line = _grep(path, needle)
                if line is None:
                    continue
                found.append(f"{_shown(folder, path)}: {line}")
            else:
                found.append(_shown(folder, path))
        if seen > SEARCH_MAX_FILES or len(found) >= SEARCH_MAX_RESULTS:
            break
    if not found:
        return f"Nothing found in {_shown(folder, full)}."
    note = " (stopped early: narrow the search)" if seen > SEARCH_MAX_FILES or len(found) >= SEARCH_MAX_RESULTS else ""
    return f"{len(found)} result(s){note}:\n" + "\n".join(found)


def _grep(path: str, needle: str):
    """The first line containing `needle`, or None (binary and big files skipped)."""
    from app.core import attachments

    try:
        if os.path.getsize(path) > SEARCH_FILE_BYTES:
            return None
        with open(path, "rb") as f:
            data = f.read()
        text = attachments.extract_text(os.path.basename(path), data, limit=SEARCH_FILE_BYTES)["text"]
    except Exception:  # noqa: BLE001 — unreadable file: not a match
        return None
    for i, line in enumerate(text.splitlines(), 1):
        if needle in line.lower():
            return f"line {i}: {line.strip()[:160]}"
    return None


def _recycle(path: str) -> None:
    """To the Recycle Bin (Windows), so a delete can be undone."""
    if os.name != "nt":
        raise OSError("deleting is only supported on Windows (Recycle Bin)")
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]

    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
    op = SHFILEOPSTRUCTW(None, FO_DELETE, path + "\0", None,
                         FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI, False, None, None)
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc or op.fAnyOperationsAborted:
        raise OSError(f"could not move it to the Recycle Bin (code {rc})")


def _change(ctx, args) -> str:
    action = args.get("action")
    if action not in ACTIONS:
        raise ValueError(f"unknown action: {action}")
    folder, full = _resolve(ctx, args.get("path"))
    shown = _shown(folder, full)
    if folder["access"] == "read":
        return f"Not allowed: {folder['label']} is read-only."
    dest_folder = dest = None
    if action in ("move", "copy"):
        dest_folder, dest = _resolve(ctx, args.get("destination"))
        if dest_folder["access"] == "read":
            return f"Not allowed: {dest_folder['label']} is read-only."
        if os.path.isdir(dest) and os.path.exists(full):
            dest = os.path.join(dest, os.path.basename(full))
    content = args.get("content")
    content = "" if content is None else str(content)
    if len(content) > WRITE_MAX_CHARS:
        raise ValueError("the text is too long")

    # Check before asking, so the user isn't asked for something that fails.
    if action == "create_file" and os.path.exists(full):
        raise ValueError(f"{shown} already exists (use overwrite_file or edit_file)")
    if action in ("overwrite_file", "edit_file") and not os.path.isfile(full):
        raise FileNotFoundError(shown)
    if action in ("move", "copy", "delete") and not os.path.exists(full):
        raise FileNotFoundError(shown)
    if action in ("move", "copy") and os.path.exists(dest):
        raise ValueError(f"{_shown(dest_folder, dest)} already exists")
    if full.rstrip("\\/") == folder["path"].rstrip("\\/") and action in ("move", "delete"):
        return "Not allowed: that is one of the library folders itself."
    new_text = None
    if action == "edit_file":
        old = str(args.get("old_text") or "")
        with open(full, encoding="utf-8", errors="strict") as f:
            text = f.read()
        if not old or text.count(old) != 1:
            raise ValueError("old_text must appear exactly once in the file" if old else "old_text is empty")
        new_text = text.replace(old, str(args.get("new_text") or ""), 1)

    detail = {
        "create_file": content[:400], "overwrite_file": content[:400], "append_file": content[:400],
        "edit_file": f"- {str(args.get('old_text') or '')[:250]}\n+ {str(args.get('new_text') or '')[:250]}",
        "move": f"→ {_shown(dest_folder, dest)}" if dest else "", "copy": f"→ {_shown(dest_folder, dest)}" if dest else "",
        "create_folder": "", "delete": "",
    }[action]
    for f in {folder["id"]: folder, **({dest_folder["id"]: dest_folder} if dest_folder else {})}.values():
        if _needs_ok(f, action) and not _ask(ctx, f, action, shown, detail):
            return f"The user did not allow it ({action} {shown}). Don't retry unless they ask."

    if action in ("create_file", "overwrite_file"):
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".auravox-tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        os.replace(tmp, full)
        done = f"saved {shown} ({len(content)} characters)"
    elif action == "append_file":
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "a", encoding="utf-8", newline="") as f:
            f.write(content)
        done = f"added {len(content)} characters to {shown}"
    elif action == "edit_file":
        tmp = full + ".auravox-tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(new_text)
        os.replace(tmp, full)
        done = f"edited {shown}"
    elif action == "create_folder":
        os.makedirs(full, exist_ok=True)
        done = f"created the folder {shown}"
    elif action == "move":
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(full, dest)
        done = f"moved {shown} → {_shown(dest_folder, dest)}"
    elif action == "copy":
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.isdir(full):
            shutil.copytree(full, dest)
        else:
            shutil.copy2(full, dest)
        done = f"copied {shown} → {_shown(dest_folder, dest)}"
    else:
        _recycle(full)
        done = f"sent {shown} to the Recycle Bin"
    try:
        from app.webui.server_log import log

        log("folders", f"{ctx.assistant or 'assistant'}: {done}")
    except Exception:  # noqa: BLE001
        pass
    ctx.emit({"type": "folders", "text": done})
    return "Done: " + done
