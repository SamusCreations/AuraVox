"""Commands: the assistants run PowerShell or cmd commands on this PC.

Off by default. Set in Shared settings → Plugins → Folder library
(`commands` in config/folders.json, see folders.settings()):

- "off": no command tool.
- "ask": every command shows the user a card (the command, the shell and the
  folder) and runs only if they allow it.
- "auto": runs without asking in folders with "full" access; in the others
  it still asks.

A command always runs in a library folder (its working directory), never
in a "read only" one, and only for administrator profiles. A command can
touch anything the user's account can, so the card shows exactly what will
run. Output is captured (no window, no input) and cut to fit the model's
context; a command that runs past its time limit is stopped with its child
processes.
"""
import os
import subprocess
import time

from app.skills import folders

NAME = "commands"
MIN_ROLE = "admin"

RUN = "run_command"
SHELLS = ("powershell", "cmd")
DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 600
OUT_HEAD = 4_000
OUT_TAIL = 12_000


def _workdirs(ctx) -> list:
    if folders.settings()["commands"] == "off":
        return []
    return [f for f in folders._usable(ctx) if f["access"] != "read"]


def context(ctx) -> str:
    dirs = _workdirs(ctx)
    if not dirs:
        return ""
    return ("You can run PowerShell or cmd commands on this PC with run_command (working folder: one of "
            + ", ".join(f["label"] for f in dirs) + "). Use it when the user asks for something a command "
            "does (run a script, install, build, check the system…); prefer the file tools to read or write files. "
            "Some commands need the user's OK first: just call the tool.")


def tools(ctx) -> list:
    dirs = _workdirs(ctx)
    if not dirs:
        return []
    return [{"type": "function", "function": {
        "name": RUN,
        "description": ("Run a command in PowerShell (default) or cmd on the user's Windows PC and get its output. "
                        "No interactive input: pass every answer as arguments."),
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string", "description": "The command line, exactly as it would be typed."},
            "shell": {"type": "string", "enum": list(SHELLS)},
            "folder": {"type": "string", "description": "Working folder: a library folder name or a path inside one. "
                                                        f"Default: {dirs[0]['label']}."},
            "timeout_seconds": {"type": "integer", "description": f"Stop it after this long (default {DEFAULT_TIMEOUT}, "
                                                                  f"max {MAX_TIMEOUT})."},
        }, "required": ["command"]}}}]


def call(name: str, args: dict, ctx):
    if name != RUN:
        return None
    dirs = _workdirs(ctx)
    if not dirs:
        return "Running commands is turned off."
    command = str(args.get("command") or "").strip()
    if not command:
        return "Could not do it: empty command."
    shell = args.get("shell") if args.get("shell") in SHELLS else "powershell"
    try:
        folder, cwd = folders._resolve(ctx, args.get("folder") or dirs[0]["label"])
    except PermissionError as e:
        return f"Not allowed: {e} is outside the folders the user shared."
    except ValueError as e:
        return f"Could not do it: {e}"
    if folder["access"] == "read":
        return f"Not allowed: {folder['label']} is read-only, commands can't run there."
    if not os.path.isdir(cwd):
        return f"Not found: {folders._shown(folder, cwd)} is not a folder."
    try:
        limit = max(5, min(int(args.get("timeout_seconds") or DEFAULT_TIMEOUT), MAX_TIMEOUT))
    except (TypeError, ValueError):
        limit = DEFAULT_TIMEOUT
    shown = folders._shown(folder, cwd)
    mode = folders.settings()["commands"]
    if (mode == "ask" or folder["access"] != "full") and not folders._ask(
            ctx, folder, "run_command", shown, f"{'PowerShell' if shell == 'powershell' else 'cmd'}> {command}", scope="cmd:"):
        return "The user did not allow running that command. Don't retry unless they ask."
    code, output, seconds, killed = run(command, shell, cwd, limit)
    _log(ctx, shell, command, shown, code, seconds, killed)
    ctx.emit({"type": "command", "shell": shell, "command": command[:500], "folder": shown, "exit": code,
              "seconds": round(seconds, 1), "timeout": killed, "output": output[-3000:]})
    head = (f"Stopped after {limit} s (time limit)." if killed else f"Exit code {code}") + f", {seconds:.1f} s, in {shown}."
    return head + ("\n" + output if output.strip() else "\n(no output)")


def run(command: str, shell: str, cwd: str, limit: int):
    """(exit code, output, seconds, timed out). Output: stdout and stderr
    together, the start and the end if it is long."""
    if shell == "powershell":
        argv = ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
                "[Console]::OutputEncoding = [Text.Encoding]::UTF8; $ProgressPreference = 'SilentlyContinue'; " + command]
    else:
        argv = ["cmd.exe", "/d", "/s", "/c", f"chcp 65001 >nul & {command}"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    t0 = time.time()
    proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            creationflags=flags)
    killed = False
    try:
        raw, _ = proc.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        killed = True
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            proc.kill()
        raw, _ = proc.communicate()
    text = (raw or b"").decode("utf-8", errors="replace").replace("\r\n", "\n")
    if len(text) > OUT_HEAD + OUT_TAIL:
        text = f"{text[:OUT_HEAD]}\n[… {len(text) - OUT_HEAD - OUT_TAIL} characters cut …]\n{text[-OUT_TAIL:]}"
    return proc.returncode, text, time.time() - t0, killed


def _log(ctx, shell, command, shown, code, seconds, killed) -> None:
    try:
        from app.webui.server_log import log

        log("commands", f"{ctx.assistant or 'assistant'} ran in {shown} ({shell}): {command[:200]} → "
                        + ("stopped (time limit)" if killed else f"exit {code}") + f" in {seconds:.1f}s",
            "warn" if killed or code else "info")
    except Exception:  # noqa: BLE001
        pass
