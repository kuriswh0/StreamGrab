"""Small cross-platform layer (macOS / Windows) for process handling and app folders.

Import this before anything that starts subprocesses. On Windows it makes every child process
(yt-dlp, ffmpeg, ffprobe, the chat renderer) start without a console window and decode its text
output as UTF-8, so the app never flashes black windows or trips over non-ASCII titles.
"""
import os
import signal
import subprocess
import sys

WINDOWS = os.name == "nt"
MAC = sys.platform == "darwin"

if WINDOWS:
    _CREATE_NO_WINDOW = 0x08000000
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")  # yt-dlp.exe prints titles as UTF-8
    os.environ.setdefault("PYTHONUTF8", "1")

    class _QuietPopen(subprocess.Popen):
        def __init__(self, *args, **kw):
            flags = kw.get("creationflags", 0) | _CREATE_NO_WINDOW
            if kw.pop("start_new_session", False):
                flags |= subprocess.CREATE_NEW_PROCESS_GROUP
            kw["creationflags"] = flags
            if (kw.get("text") or kw.get("universal_newlines")) and not kw.get("encoding"):
                kw["encoding"] = "utf-8"
                kw.setdefault("errors", "replace")
            super().__init__(*args, **kw)

    subprocess.Popen = _QuietPopen  # subprocess.run() and friends look this name up at call time


def signal_group(proc, sig):
    """Signals a subprocess and everything it started (yt-dlp runs ffmpeg as a child).

    Windows has no process-group signals for windowless children, so any signal ends the
    whole process tree; callers recover partial live recordings from the .part file.
    """
    if not proc or proc.poll() is not None:
        return
    if WINDOWS:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        return
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        try:
            proc.send_signal(sig)
        except ProcessLookupError:
            pass


def kill_tree(proc):
    signal_group(proc, getattr(signal, "SIGKILL", signal.SIGTERM))


def cache_dir(*parts):
    if WINDOWS:
        base = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local"), "StreamGrab")
    elif MAC:
        base = os.path.expanduser("~/Library/Caches/StreamGrab")
    else:
        base = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "streamgrab")
    return os.path.join(base, *parts)


# Windows only lets the foreground app bring windows to the front, and that's the StreamGrab window
# (Edge), not this background process: without help the dialog opens behind it, invisible. So it gets a
# visible always-on-top owner and takes the focus (the Alt key press is the standard way to be allowed).
_FRONT = (
    "Add-Type -AssemblyName System.Windows.Forms;"
    "Add-Type -Namespace SG -Name W -MemberDefinition '"
    "[DllImport(\"user32.dll\")] public static extern bool SetForegroundWindow(System.IntPtr h);"
    "[DllImport(\"user32.dll\")] public static extern void keybd_event(byte k, byte s, uint f, System.UIntPtr e);';"
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "$o=New-Object System.Windows.Forms.Form -Property @{TopMost=$true;ShowInTaskbar=$false;Opacity=0;"
    "FormBorderStyle='None';StartPosition='CenterScreen';Width=1;Height=1};"
)
_SHOW = (
    "$o.Add_Shown({[SG.W]::keybd_event(0x12,0,0,[UIntPtr]::Zero);[SG.W]::keybd_event(0x12,0,2,[UIntPtr]::Zero);"
    "[void][SG.W]::SetForegroundWindow($o.Handle);$o.Activate();"
    "if($d.ShowDialog($o) -eq 'OK'){[Console]::Out.Write(RESULT)};$o.Close()});"
    "[void]$o.ShowDialog()"
)


def _dialog(setup, result, env=None):
    script = _FRONT + setup + _SHOW.replace("RESULT", result)
    p = subprocess.run(["powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-Command", script],
                       capture_output=True, text=True, env=env, timeout=600)
    return p.stdout or ""


def pick_folder(current=""):
    """Native folder dialog on Windows (the macOS app has its own). Returns a path or ''."""
    if not WINDOWS:
        return ""
    setup = ("$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
             "$d.Description='Choose where StreamGrab saves downloads';$d.ShowNewFolderButton=$true;"
             "if($env:SG_CURRENT -and (Test-Path $env:SG_CURRENT)){$d.SelectedPath=$env:SG_CURRENT};")
    env = {**os.environ, "SG_CURRENT": os.path.expanduser(current or "")}
    return _dialog(setup, "$d.SelectedPath", env).strip()


def pick_files():
    """Native multi-file dialog on Windows (the macOS app has its own). Returns a list of paths."""
    if not WINDOWS:
        return []
    setup = ("$d=New-Object System.Windows.Forms.OpenFileDialog;$d.Multiselect=$true;"
             "$d.Title='Choose audio files to convert';"
             "$d.Filter='Audio and video|*.mp3;*.flac;*.wav;*.aif;*.aiff;*.ogg;*.opus;*.m4a;*.aac;*.wma;*.alac;*.ape;"
             "*.wv;*.mka;*.ac3;*.mp4;*.mkv;*.mov;*.webm|All files|*.*';")
    return [l.strip() for l in _dialog(setup, "($d.FileNames -join \"`n\")").splitlines() if l.strip()]


def reveal(path, select=True):
    """Shows a file (selected) or a folder in Finder / File Explorer, in front of the StreamGrab window.

    A file that has since been moved or deleted shows the folder it was in, if that still exists."""
    if select and not os.path.exists(path):
        path, select = os.path.dirname(path), False
        while path and not os.path.isdir(path) and os.path.dirname(path) != path:
            path = os.path.dirname(path)
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    if MAC:
        subprocess.Popen(["open", "-R", path] if select else ["open", path])  # `open` brings Finder forward
    elif WINDOWS:
        _reveal_windows(os.path.normpath(path), select)
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path) if select else path])


def _reveal_windows(path, select):
    import ctypes
    import time
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.FindWindowExW.restype = wintypes.HWND
    user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.GetForegroundWindow.restype = wintypes.HWND

    def explorer_windows():
        found, h = [], None
        while True:
            h = user32.FindWindowExW(None, h, "CabinetWClass", None)
            if not h:
                return found
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(h, buf, 512)
            found.append((h, buf.value))

    before = {h for h, _ in explorer_windows()}
    # Only the app in front may bring a window forward, and that's the StreamGrab window (Edge), not
    # this background process. Pressing and releasing Alt is the standard way to be allowed; letting
    # any process take the foreground covers Explorer bringing its own window up.
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 2, 0)
    user32.AllowSetForegroundWindow(-1)
    # One string: explorer wants /select,"C:\path" as a single argument, which list quoting breaks.
    subprocess.Popen(f'explorer /select,"{path}"' if select else f'explorer "{path}"')
    folder = os.path.basename(os.path.dirname(path) if select else path) or path
    target = None
    for i in range(40):  # up to 4 s for the window to appear
        time.sleep(0.1)
        wins = explorer_windows()
        new = [h for h, _ in wins if h not in before]
        named = [h for h, title in wins if title == folder or title.startswith(folder + " - ")]
        target = (new or [None])[0] or (named[0] if named and i > 10 else None)
        if target:
            break
    if not target:
        return
    if user32.IsIconic(target):
        user32.ShowWindow(target, 9)  # SW_RESTORE
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 2, 0)
    user32.SetForegroundWindow(target)
    user32.BringWindowToTop(target)
