#!/usr/bin/env python3
# ════════════════════════════════════════════════════════════════════
#  promptring — cross-platform notification orchestrator for Copilot CLI
# ════════════════════════════════════════════════════════════════════
#  ONE entrypoint for every OS. All OS-independent work (read the hook
#  payload, summarise the agent's last message, resolve the session
#  label, look up the category, compose the banner, pick the sound) lives
#  here. Only the final delivery is native, isolated behind deliver():
#
#      macOS  → Promptring.app (UNUserNotificationCenter) + afplay
#      Windows→ WinRT toast (PowerShell 5.1) + taskbar badge + MediaPlayer
#      Linux  → notify-send (libnotify) + paplay/aplay
#      WSL    → inline WinRT toast via powershell.exe (no Windows-side
#               install needed) → notify-send/WSLg fallback
#
#  The banner design is identical everywhere (the macOS reference):
#      promptring — <session>     ← title
#      <emoji> <status>           ← subtitle
#      <summary>                  ← body
#
#  Usage:  promptring.py <category> [message]    (hook JSON optional on STDIN)
#  Silent + never fails the calling turn (always exits 0).
# ════════════════════════════════════════════════════════════════════
import sys, os, re, json, subprocess, platform

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
HOME_DIR   = os.path.dirname(SCRIPT_DIR)                       # install root
CONFIG     = os.environ.get("COPILOT_NOTIFY_CONFIG") or os.path.join(HOME_DIR, "categories.conf")
SOUNDS_DIR = os.path.join(HOME_DIR, "sounds")
CUSTOM_DIR = os.path.join(SOUNDS_DIR, "custom")                # user-supplied tone
STATE_FILE = os.environ.get("PROMPTRING_STATE") or os.path.join(HOME_DIR, "state.json")
ICON_PNG   = os.path.join(HOME_DIR, "app", "icon.png")
AUMID      = "com.promptring.notifier"
# Default-registered Windows PowerShell AUMID — lets the WSL-only inline path
# raise a real toast without any Windows-side install or AUMID registration.
WSL_FALLBACK_AUMID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

# Reuse the shared enricher (same dir) for the one-line summary.
sys.path.insert(0, SCRIPT_DIR)
try:
    import enrich_context  # type: ignore
except Exception:
    enrich_context = None


# ── platform detection ──────────────────────────────────────────────
def _is_wsl():
    if platform.system() != "Linux":
        return False
    try:
        with open("/proc/version", "r") as fh:
            return "microsoft" in fh.read().lower()
    except Exception:
        return False

IS_MACOS   = platform.system() == "Darwin"
IS_WINDOWS = platform.system() == "Windows" or os.name == "nt"
IS_WSL     = _is_wsl()
IS_LINUX   = platform.system() == "Linux" and not IS_WSL


# ── persisted state (mute + custom tone) ────────────────────────────
#  A tiny JSON file the hook reads on every delivery and the CLI flags
#  write. It's what lets `promptring --mute` / `--tring` set in one
#  terminal affect the notifications fired from another. Absent/empty =>
#  {} => every code path behaves exactly as before these features.
def load_state():
    """The persisted state dict, or {} on any error (never raises)."""
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state):
    """Persist `state` to STATE_FILE atomically. Returns True on success.

    Writes to a temp file in the same directory, fsyncs it, then renames it
    into place — os.replace is atomic on POSIX and Windows, so a concurrent
    reader (or a crash mid-write) can never see a half-written/corrupt
    state.json and lose the user's mute/tone settings."""
    import tempfile
    try:
        d = os.path.dirname(STATE_FILE) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, STATE_FILE)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        return True
    except Exception:
        return False


# ── hook payload + enrichment ───────────────────────────────────────
def read_payload():
    """Return the hook JSON dict (empty if none / not piped)."""
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        raw = sys.stdin.read()
    except Exception:
        return {}
    if not raw or not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {}


def enrich(payload):
    """(folder, summary, last_msg) derived from the hook payload.

    `last_msg` is the raw final assistant message (used to tell whether the
    agent is asking the user for direction vs. reporting completion).
    Any field may be ''."""
    cwd = payload.get("cwd") or ""
    folder = os.path.basename(cwd.rstrip("/\\")) if cwd else ""
    summary, last_msg = "", ""
    if enrich_context is not None:
        sid = payload.get("session_id") or payload.get("sessionId") or ""
        tp  = payload.get("transcript_path") or payload.get("transcriptPath") or ""
        try:
            last_msg = enrich_context.last_assistant_message(
                tp, sid, trigger_ts_ms=payload.get("timestamp"), wait=IS_WSL) or ""
            summary = enrich_context.summarize(last_msg)
        except Exception:
            summary, last_msg = "", ""
    return folder, summary, last_msg


# ── intent: is the agent asking for direction, or reporting done? ────
#  The Copilot CLI fires `agentStop` on *every* turn-end with a hardcoded
#  stop reason, so it can't tell us "done" from "waiting on you". A turn is
#  an input request only when the agent's *final sentence is a direct
#  question* (ends with '?'). Polite trailing offers on already-finished
#  work ("Let me know if you want tweaks.", "Your call.") are statements,
#  not questions, and must stay 'done' — over-eager phrase matching here was
#  flipping ordinary completions into false "needs input" banners. Genuine
#  mid-turn asks still arrive authoritatively via the permission/elicitation
#  hooks and the ask_user instruction block, so this stays conservative.


def _final_sentence(text):
    """The agent's closing sentence, ignoring fenced code blocks."""
    text = re.sub(r"```.*?```", "", text or "", flags=re.DOTALL)
    text = " ".join(l.strip() for l in text.splitlines() if l.strip())
    if not text:
        return ""
    sentences = re.findall(r"[^.!?]*[.!?]", text)
    return (sentences[-1] if sentences else text).strip()


def is_input_request(text):
    """True only when the agent's closing sentence is a direct question."""
    if not text:
        return False
    return _final_sentence(text).endswith("?")


def autoinput_enabled():
    return os.environ.get("PROMPTRING_AUTO_INPUT", "1").lower() not in (
        "0", "false", "no", "off")


# ── session label (the human-recognisable terminal tab) ─────────────
def _run(cmd, inp=None, timeout=4):
    try:
        p = subprocess.run(cmd, input=inp, capture_output=True,
                           text=True, timeout=timeout)
        return p.stdout
    except Exception:
        return ""


def _macos_tab_title():
    """The iTerm2/Terminal tab title for the session that fired (matched by
    TTY), via AppleScript. Falls back silently on other terminals."""
    if not IS_MACOS:
        return ""
    pty = _macos_find_pty()
    if not pty or pty == "/dev/tty":
        return ""
    term = os.environ.get("TERM_PROGRAM", "")
    script = ""
    if term == "iTerm.app":
        script = (
            'tell application "iTerm2"\n'
            '  repeat with w in windows\n'
            '    repeat with t in tabs of w\n'
            '      repeat with s in sessions of t\n'
            f'        if (tty of s) is "{pty}" then return (name of s)\n'
            '      end repeat\n'
            '    end repeat\n'
            '  end repeat\n'
            'end tell\n'
            'return ""')
    elif term == "Apple_Terminal":
        script = (
            'tell application "Terminal"\n'
            '  repeat with w in windows\n'
            '    repeat with t in tabs of w\n'
            f'      if (tty of t) is "{pty}" then\n'
            '        try\n'
            '          set ct to custom title of t\n'
            '          if ct is not "" then return ct\n'
            '        end try\n'
            '        return (name of w)\n'
            '      end if\n'
            '    end repeat\n'
            '  end repeat\n'
            'end tell\n'
            'return ""')
    else:
        return ""
    out = _run(["osascript", "-e", script]).replace("\r", " ").replace("\n", " ").strip()
    return out


def _macos_find_pty():
    """Outermost real, writable TTY in the process-ancestor chain — the
    terminal emulator's session PTY (the agent runs on a captured sub-PTY)."""
    pid = os.getppid()
    result = ""
    for _ in range(16):
        line = _run(["ps", "-o", "ppid=,tty=,comm=", "-p", str(pid)]).strip()
        if not line:
            break
        parts = line.split()
        if len(parts) < 2:
            break
        ppid, tty = parts[0], parts[1]
        if tty and tty not in ("??", "?"):
            dev = "/dev/" + tty
            if os.access(dev, os.W_OK):
                result = dev
        if ppid in ("", "0", "1"):
            break
        try:
            pid = int(ppid)
        except ValueError:
            break
    if result:
        return result
    return "/dev/tty" if os.access("/dev/tty", os.W_OK) else ""


def _windows_terminal_title():
    """The Windows Terminal window title (all Copilot tabs share one WT
    window, so its MainWindowTitle is the active session). Works from WSL
    too via powershell.exe interop."""
    ps = _powershell_exe()
    if not ps:
        return ""
    cmd = ("$ErrorActionPreference='SilentlyContinue';"
           "(Get-Process WindowsTerminal | Where-Object { $_.MainWindowHandle -ne 0 } |"
           " Select-Object -First 1).MainWindowTitle")
    out = _run([ps, "-NoProfile", "-Command", cmd]).replace("\r", "").strip()
    return out


def session_label(folder):
    """Resolve the tab/session label, with the working-folder as fallback
    (never the home dir, whose basename is just the username = noise)."""
    label = ""
    if IS_MACOS:
        label = _macos_tab_title()
    elif IS_WINDOWS or IS_WSL:
        label = _windows_terminal_title()
    if not label and folder and folder != os.path.basename(os.path.expanduser("~")):
        label = folder
    return label


# ── category lookup + composition ───────────────────────────────────
def parse_category(key):
    """(emoji, status, sound_name) for `key` from categories.conf.
    Format: key | emoji | title | subtitle | sound  (title col unused)."""
    emoji = status = sound = ""
    if os.path.isfile(CONFIG):
        try:
            with open(CONFIG, encoding="utf-8") as fh:
                for line in fh:
                    t = line.strip()
                    if not t or t.startswith("#"):
                        continue
                    cols = [c.strip() for c in t.split("|")]
                    if len(cols) < 5:
                        continue
                    if cols[0] == key:
                        emoji, status, sound = cols[1], cols[3], cols[4]
                        break
        except Exception:
            pass
    if not status:                       # unknown category → graceful default
        status, emoji, sound = key, "🔔", "tring"
    return emoji, status, sound


def compose(key, message, label, summary):
    """Build the banner fields (the macOS reference layout)."""
    emoji, status, sound_name = parse_category(key)
    body = message or summary or ""
    title_line = f"promptring — {label}" if label else "promptring"
    subtitle_line = f"{emoji} {status}".strip() if emoji else status
    # A user-set custom tone (`--tring`) overrides the per-category sound for
    # every notification; otherwise fall back to the resolved category sound.
    tone = custom_tone()
    return {
        "category": key,
        "title": title_line,
        "subtitle": subtitle_line,
        "body": body,
        "status": status,
        "label": label,
        "icon": ICON_PNG,
        "sound_name": ("custom" if tone else sound_name),
        "sound_file": (tone or resolve_sound(sound_name)),
    }


def resolve_sound(name):
    """Absolute path to the sound file, or '' for silent/'-'/not-found.
    Bundled sounds first (keeps it standalone); on macOS also honour plain
    system-sound names (~/Library/Sounds, /System/Library/Sounds)."""
    if not name or name == "-":
        return ""
    dirs = [SOUNDS_DIR]
    exts = ["wav", "aiff", "mp3", "m4a", "caf"]
    if IS_MACOS:
        dirs += [os.path.expanduser("~/Library/Sounds"), "/System/Library/Sounds"]
    for d in dirs:
        for ext in exts:
            cand = os.path.join(d, f"{name}.{ext}")
            if os.path.isfile(cand):
                return cand
    return ""


def sound_enabled():
    # Env off wins (unchanged). A stored mute is authoritative too — an
    # explicit COPILOT_NOTIFY_SOUND=1 does NOT override `promptring --mute`.
    if os.environ.get("COPILOT_NOTIFY_SOUND", "1").lower() in (
            "0", "false", "no", "off"):
        return False
    if load_state().get("muted"):
        return False
    return True


def custom_tone():
    """Absolute path to the user's custom tone (from `--tring`), or '' if
    none is set or the stored file has since gone missing."""
    tone = load_state().get("tone") or ""
    return tone if tone and os.path.isfile(tone) else ""


# ── delivery backends ───────────────────────────────────────────────
def _dbg(msg):
    """Log to stderr + a log file when PROMPTRING_DEBUG is set; silent otherwise.
    The orchestrator is fire-and-forget by design, so failures are normally
    invisible — this makes them inspectable when debugging (e.g. broken WSL
    interop) without ever disrupting the calling turn."""
    if os.environ.get("PROMPTRING_DEBUG", "").lower() not in ("1", "true", "yes", "on"):
        return
    line = f"[promptring] {msg}"
    try:
        sys.stderr.write(line + "\n")
    except Exception:
        pass
    try:
        with open(os.path.join(HOME_DIR, "promptring.log"), "a") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _spawn(cmd):
    """Fire-and-forget a detached child; never block the hook.

    Returns True if the process was launched, False if it could not be (e.g.
    the binary is missing, or WSL interop is down so a Windows .exe fails with
    ENOEXEC — Popen raises synchronously in that case). Callers use the result
    to fall back to another backend."""
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        return True
    except Exception as e:
        _dbg(f"_spawn failed for {(cmd[0] if cmd else '?')!r}: {e}")
        return False


def deliver_macos(spec):
    app_bin = os.path.join(HOME_DIR, "platform", "macos",
                           "Promptring.app", "Contents", "MacOS", "promptring")
    delivered = False
    if os.path.exists(app_bin):
        _spawn([app_bin, "--title", spec["title"],
                "--subtitle", spec["subtitle"], "--message", spec["body"]])
        delivered = True
        # iTerm bonus: bounce the dock to grab attention.
        if os.environ.get("TERM_PROGRAM") == "iTerm.app":
            pty = _macos_find_pty()
            if pty and pty != "/dev/tty":
                try:
                    with open(pty, "w") as fh:
                        fh.write("\033]1337;RequestAttention=yes\033\\")
                except Exception:
                    pass
    if sound_enabled() and spec["sound_file"]:
        _spawn(["afplay", spec["sound_file"]])
    return delivered


def _powershell_exe():
    """Path to Windows PowerShell 5.1 (has the WinRT toast projection).
    On Windows prefer System32; on WSL use the interop powershell.exe."""
    if IS_WINDOWS:
        cand = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                            "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        return cand if os.path.exists(cand) else "powershell.exe"
    if IS_WSL:
        for p in ("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
                  "powershell.exe"):
            if p == "powershell.exe" or os.path.exists(p):
                return p
    return ""


def _winpath(path):
    """Translate a path to a Windows path when on WSL (no-op on Windows)."""
    if IS_WSL and path:
        out = _run(["wslpath", "-w", path]).strip()
        return out or path
    return path


def deliver_windows(spec):
    ps = _powershell_exe()
    if not ps:
        return False
    toast = os.path.join(HOME_DIR, "platform", "windows", "toast.ps1")
    args = [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", toast,
            "-Title",    spec["title"],
            "-Subtitle", spec["subtitle"],
            "-Body",     spec["body"],
            "-Status",   spec["status"],
            "-Label",    spec.get("label") or "",
            "-Icon",     _winpath(spec["icon"]),
            "-Aumid",    AUMID]
    sound = spec["sound_file"]
    if sound:
        sound = _winpath(sound)
    if sound and sound_enabled():
        args += ["-Sound", sound]
    return _spawn(args)


def deliver_linux(spec):
    delivered = False
    if _which("notify-send"):
        body = spec["body"]
        # notify-send: arg1=summary, arg2=body. Fold subtitle into the body.
        full_body = spec["subtitle"]
        if body:
            full_body = full_body + "\n" + body if full_body else body
        cmd = ["notify-send", "-a", "promptring",
               "-i", spec["icon"], spec["title"], full_body]
        delivered = _spawn(cmd)
    if sound_enabled() and spec["sound_file"]:
        for player in ("paplay", "aplay", "canberra-gtk-play"):
            if _which(player):
                if player == "canberra-gtk-play":
                    _spawn([player, "-f", spec["sound_file"]])
                else:
                    _spawn([player, spec["sound_file"]])
                break
    return delivered


def _which(name):
    from shutil import which
    return which(name)


# ── WSL-only delivery (no Windows-side promptring install required) ──
def _win_temp():
    """(win_path, wsl_path) for %TEMP%\\promptring, created. ('','') on failure.
    Assets must live on a Windows-LOCAL path — WinRT toasts cannot load images
    or sounds from \\\\wsl.localhost\\ UNC paths."""
    ps = _powershell_exe()
    if not ps:
        return "", ""
    win = _run([ps, "-NoProfile", "-Command", "$env:TEMP"]).strip()
    if not win:
        return "", ""
    win += r"\promptring"
    wsl = _run(["wslpath", win]).strip()
    if not wsl:
        return "", ""
    try:
        os.makedirs(wsl, exist_ok=True)
    except Exception:
        return "", ""
    return win, wsl


def _stage(src, win_dir, wsl_dir):
    """Copy an asset into the Windows temp dir (skip if already current).
    Returns its Windows path, or '' on failure. The staged name is prefixed
    with a stable hash of the source path so two different assets that share a
    basename (e.g. icon.png) and size can't collide in %TEMP%."""
    if not src or not os.path.isfile(src) or not win_dir:
        return ""
    import shutil, hashlib
    h = hashlib.md5(os.path.abspath(src).encode("utf-8")).hexdigest()[:8]
    name = f"{h}_{os.path.basename(src)}"
    dst = os.path.join(wsl_dir, name)
    try:
        if not (os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src)):
            shutil.copyfile(src, dst)
    except Exception:
        return ""
    return win_dir + "\\" + name


def _play_win_sound(ps, win_sound):
    """Best-effort: play a staged custom sound via a detached MediaPlayer."""
    import base64
    # win_sound is a single-quoted PS literal; double any embedded quote so a
    # path like C:\Users\O'Connor\... can't break out of the string.
    safe = win_sound.replace("'", "''")
    s = ("Add-Type -AssemblyName PresentationCore;"
         "$p=New-Object System.Windows.Media.MediaPlayer;"
         f"$p.Open([Uri]::new('{safe}'));$p.Volume=1.0;$p.Play();"
         "Start-Sleep -Milliseconds 200;$w=0;"
         "while(-not $p.NaturalDuration.HasTimeSpan -and $w -lt 1500){Start-Sleep -Milliseconds 50;$w+=50};"
         "if($p.NaturalDuration.HasTimeSpan){Start-Sleep -Milliseconds ([int]$p.NaturalDuration.TimeSpan.TotalMilliseconds+100)};"
         "$p.Close()")
    enc = base64.b64encode(s.encode("utf-16-le")).decode("ascii")
    _spawn([ps, "-NoProfile", "-EncodedCommand", enc])


def deliver_wsl_inline(spec):
    """Self-contained WSL->Windows toast: NO Windows-side promptring install,
    NO toast.ps1, NO AUMID registration. The icon/sound are staged to Windows
    %TEMP% and the toast is shown inline via powershell.exe -EncodedCommand
    under the default-registered Windows PowerShell AUMID."""
    import base64
    ps = _powershell_exe()
    if not ps:
        return False

    win_dir, wsl_dir = _win_temp()
    win_icon  = _stage(spec.get("icon"), win_dir, wsl_dir)
    win_sound = ""
    if sound_enabled() and spec.get("sound_file"):
        win_sound = _stage(spec["sound_file"], win_dir, wsl_dir)

    def esc(s):
        s = "" if s is None else str(s)
        return (s.replace("&", "&amp;").replace("<", "&lt;")
                 .replace(">", "&gt;").replace('"', "&quot;"))

    logo = f'<image placement="appLogoOverride" src="{esc(win_icon)}"/>' if win_icon else ""
    sub  = f"<text>{esc(spec.get('subtitle'))}</text>" if spec.get("subtitle") else ""
    body = f"<text>{esc(spec.get('body'))}</text>" if spec.get("body") else ""

    # Custom sound -> play it ourselves (silent toast). Else, if sound is on,
    # use the built-in Windows notification sound. Else, stay silent.
    if win_sound:
        audio = '<audio silent="true"/>'
    elif sound_enabled():
        audio = '<audio src="ms-winsoundevent:Notification.Default"/>'
    else:
        audio = '<audio silent="true"/>'

    xml = (f'<toast><visual><binding template="ToastGeneric">'
           f'{logo}<text>{esc(spec.get("title"))}</text>{sub}{body}'
           f'</binding></visual>{audio}</toast>')

    # Never interpolate untrusted text into PowerShell source: the toast XML
    # (which embeds the agent's message) is carried as base64 and rebuilt
    # inside PowerShell, so no message content can break out of a string or
    # here-string and execute. The AUMID is a single-quoted PS literal, so
    # double any embedded quote (PowerShell's single-quote escape).
    aumid = (os.environ.get("PROMPTRING_AUMID") or WSL_FALLBACK_AUMID).replace("'", "''")
    xml_b64 = base64.b64encode(xml.encode("utf-8")).decode("ascii")
    script = (
        "$ErrorActionPreference='Stop'\n"
        "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]|Out-Null\n"
        "[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime]|Out-Null\n"
        "$doc=[Windows.Data.Xml.Dom.XmlDocument]::new()\n"
        f"$xml=[System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{xml_b64}'))\n"
        "$doc.LoadXml($xml)\n"
        f"$n=[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{aumid}')\n"
        "$n.Show([Windows.UI.Notifications.ToastNotification]::new($doc))\n"
    )
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    ok = _spawn([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc])
    if ok and win_sound:
        _play_win_sound(ps, win_sound)
    return ok


def deliver(spec):
    if IS_MACOS:
        return deliver_macos(spec)
    if IS_WINDOWS:
        return deliver_windows(spec)
    if IS_WSL:
        # WSL-only path: render the Windows toast inline via powershell.exe,
        # with NO dependency on a Windows-side promptring install. Falls back
        # to Linux/WSLg notify-send if interop is unavailable.
        if deliver_wsl_inline(spec):
            return True
        _dbg("WSL inline toast failed (interop down?); "
             "falling back to Linux/WSLg notify-send")
        return deliver_linux(spec)
    if IS_LINUX:
        return deliver_linux(spec)
    return False


# ── CLI (mute / custom tone) ────────────────────────────────────────
#  `promptring --<flag>` is the user-facing control surface, run from any
#  terminal. It only reads/writes STATE_FILE — the hook path (category
#  keys, which never start with '--') is untouched.
_USAGE = (
    "promptring - notification controls\n"
    "  promptring --check           send a test notification and play the active chime\n"
    "  promptring --mute            silence the chime (banners still show)\n"
    "  promptring --unmute          restore the chime\n"
    "  promptring --tring <path>    use <path> as the chime for all notifications\n"
    "  promptring --untring         revert to the default chime\n"
    "  promptring --status          show the current mute state + active tone\n"
    "  promptring --info            show all available commands\n"
    "  promptring --help, -h        aliases for --info")


def _invalid_command(args):
    command = " ".join(args)
    print(f"promptring: invalid command '{command}'.\n\n{_USAGE}",
          file=sys.stderr)
    return 2


def _set_custom_tone(path):
    """Copy `path` into CUSTOM_DIR and record it as the active tone.
    Returns (ok, message). Resolves relative paths against the CWD."""
    src = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(src):
        return False, f"promptring: no such file: {path}"
    import shutil
    warn = ""
    if os.path.splitext(src)[1].lower().lstrip(".") not in (
            "wav", "aiff", "mp3", "m4a", "caf", "ogg", "flac"):
        warn = ("\n  ! unusual audio extension - it may not play on every "
                "platform (Linux paplay/aplay favour wav/ogg/flac).")
    try:
        # Keep exactly one active tone: clear any prior copy first.
        if os.path.isdir(CUSTOM_DIR):
            shutil.rmtree(CUSTOM_DIR)
        os.makedirs(CUSTOM_DIR, exist_ok=True)
        dst = os.path.join(CUSTOM_DIR, os.path.basename(src))
        shutil.copyfile(src, dst)
    except Exception as e:
        return False, f"promptring: could not set tone ({e})"
    state = load_state()
    state["tone"] = dst
    if not save_state(state):
        return False, "promptring: could not write state file"
    return True, f"promptring: custom tone set -> {os.path.basename(dst)}{warn}"


def _clear_custom_tone():
    """Drop the custom tone and its copy; revert to the bundled chime.
    Returns True if the state write succeeded."""
    import shutil
    state = load_state()
    state.pop("tone", None)
    ok = save_state(state)
    try:
        if os.path.isdir(CUSTOM_DIR):
            shutil.rmtree(CUSTOM_DIR)
    except Exception:
        pass
    return ok


def handle_cli(args):
    """Dispatch a `--flag` invocation. Prints a short confirmation and
    returns an exit code. Never touches notification delivery."""
    if not args:
        return _invalid_command(args)
    flag = args[0]
    if flag in ("--mute", "--unmute"):
        if len(args) != 1:
            return _invalid_command(args)
        state = load_state()
        state["muted"] = (flag == "--mute")
        if not save_state(state):
            print("promptring: could not write state file - setting not saved.")
            return 1
        print("promptring: chime muted (banners still show)." if state["muted"]
              else "promptring: chime unmuted.")
        return 0
    if flag == "--tring":
        if len(args) != 2 or not args[1]:
            if len(args) > 2:
                return _invalid_command(args)
            print("promptring: --tring needs a path to an audio file.\n\n" + _USAGE,
                  file=sys.stderr)
            return 2
        ok, msg = _set_custom_tone(args[1])
        print(msg)
        return 0 if ok else 1
    if flag == "--untring":
        if len(args) != 1:
            return _invalid_command(args)
        if not _clear_custom_tone():
            print("promptring: could not write state file - setting not saved.")
            return 1
        print("promptring: reverted to the default chime.")
        return 0
    if flag == "--status":
        if len(args) != 1:
            return _invalid_command(args)
        state = load_state()
        tone = state.get("tone") or ""
        tone_disp = (os.path.basename(tone) if tone and os.path.isfile(tone)
                     else "default (tring)")
        print("promptring status:")
        print(f"  chime : {'muted' if state.get('muted') else 'on'}")
        print(f"  tone  : {tone_disp}")
        return 0
    if flag == "--check":
        if len(args) != 1:
            return _invalid_command(args)
        spec = compose("info", "Test notification delivered successfully.", "", "")
        if not deliver(spec):
            print("promptring: test notification could not be delivered.",
                  file=sys.stderr)
            return 1
        print("promptring: test notification sent.")
        return 0
    if flag in ("--info", "--help", "-h"):
        if len(args) != 1:
            return _invalid_command(args)
        print(_USAGE)
        return 0
    return _invalid_command(args)


# ── main ────────────────────────────────────────────────────────────
def main(argv):
    if len(argv) < 2 or not argv[1]:
        return 0
    if argv[1].startswith("-"):          # user-facing control flags
        return handle_cli(argv[1:])
    key = argv[1]
    message = argv[2] if len(argv) > 2 else ""
    payload = read_payload()
    folder, summary, last_msg = enrich(payload)
    label = session_label(folder)
    # agentStop fires "done" on every turn-end; if the agent actually closed
    # by asking the user for direction, deliver it as an input request instead.
    if key == "done" and not message and autoinput_enabled() and is_input_request(last_msg):
        key = "input"
    spec = compose(key, message, label, summary)
    if os.environ.get("PROMPTRING_DRYRUN", "").lower() in ("1", "true", "yes"):
        spec["platform"] = ("macos" if IS_MACOS else "windows" if IS_WINDOWS
                            else "wsl" if IS_WSL else "linux" if IS_LINUX else "unknown")
        print(json.dumps(spec))
        return 0
    ok = deliver(spec)
    _dbg(f"delivered={ok} key={key} "
         f"platform={'wsl' if IS_WSL else 'linux' if IS_LINUX else 'macos' if IS_MACOS else 'windows' if IS_WINDOWS else '?'}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except Exception:
        sys.exit(0)   # never fail the calling turn
