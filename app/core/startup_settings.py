"""What AuraVox does when the computer and the server start.

- Start with Windows: a value in HKCU\\...\\Run that opens AuraVox.bat
  minimized and without the browser. The registry is the source of truth
  (the user may also remove it from Task Manager → Startup apps).
- Preload: config/startup.json {"preload": "<assistant>", "preload_voice":
  bool}. By default nothing is preloaded and the server starts with the
  least memory possible: no model, no voice. With an assistant chosen, its
  model is loaded when the server starts and, with preload_voice, its voice
  (Supertonic or Qwen3-TTS) and Whisper too (see chat_runtime.preload).
"""
import json
import os
import sys

from app import paths

SETTINGS_JSON = os.path.join(paths.CONFIG_DIR, "startup.json")
DEFAULTS = {"preload": "", "preload_voice": True}
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "AuraVox"


def settings() -> dict:
    try:
        with open(SETTINGS_JSON, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    return {"preload": str(data.get("preload") or "")[:40],
            "preload_voice": bool(data.get("preload_voice", DEFAULTS["preload_voice"]))}


def save(changes: dict, assistant_names) -> dict:
    """Saves preload / preload_voice; ValueError if the assistant doesn't exist."""
    s = settings()
    if "preload" in changes:
        name = str(changes.get("preload") or "").strip().lower()
        if name and name not in set(assistant_names):
            raise ValueError(name)
        s["preload"] = name
    if "preload_voice" in changes:
        s["preload_voice"] = bool(changes["preload_voice"])
    os.makedirs(os.path.dirname(SETTINGS_JSON), exist_ok=True)
    tmp = SETTINGS_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)
    os.replace(tmp, SETTINGS_JSON)
    return s


def rename_assistant(old: str, new: str) -> None:
    s = settings()
    if s["preload"] == old:
        save({"preload": new}, [new])


def forget_assistant(name: str) -> None:
    s = settings()
    if s["preload"] == name:
        save({"preload": ""}, [])


# ── Start with Windows ────────────────────────────────────────────────

def autostart_command() -> str:
    """Opens AuraVox.bat minimized, without opening the browser."""
    cmd = os.environ.get("ComSpec") or r"C:\Windows\System32\cmd.exe"
    bat = os.path.join(paths.ROOT, "AuraVox.bat")
    return f'"{cmd}" /c start "AuraVox" /min "{bat}" --no-browser'


def autostart_supported() -> bool:
    return sys.platform == "win32"


def autostart_enabled() -> bool:
    if not autostart_supported():
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, RUN_VALUE)
        return bool(value)
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    if not autostart_supported():
        raise OSError("only on Windows")
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE)
            except FileNotFoundError:
                pass


def status() -> dict:
    return {**settings(), "autostart": autostart_enabled(), "autostart_supported": autostart_supported()}
