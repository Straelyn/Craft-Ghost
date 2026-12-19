"""Self-update from the newest GitHub release (exe builds only).

At launch: if GitHub has a newer release, its GhostCraft.exe is downloaded next to this one, checked against the
SHA-256 GitHub publishes for it, swapped in (a running exe can be renamed on Windows, not overwritten) and started;
this one exits. Any failure just keeps the current version. While running, a check every 3 hours offers the
update as a button instead of restarting under the player.
Start with --no-update (or create no-auto-update.txt in the app data folder) to turn it off.
"""
import hashlib, json, os, subprocess, sys, time, urllib.request

from version import VERSION

REPO = "Straelyn/Craft-Ghost"
ASSET = "GhostCraft.exe"
API = os.environ.get("GHOST_UPDATE_API") or f"https://api.github.com/repos/{REPO}/releases/latest"
ALLOWED = ("https://github.com/", "https://objects.githubusercontent.com/", "https://release-assets.githubusercontent.com/")
UA = {"User-Agent": "CraftGhost-updater", "Accept": "application/vnd.github+json"}
CHECK_EVERY_S = 3 * 3600

FROZEN = getattr(sys, "frozen", False)
state = {"available": None, "status": "", "busy": False}


def vtuple(s):
    out = []
    for part in str(s).lstrip("vV").split("."):
        num = "".join(ch for ch in part if ch.isdigit())
        out.append(int(num) if num else 0)
    return tuple(out + [0] * (3 - len(out)))


def latest(timeout=8):
    """The newest release's tag, download address, digest and size, or None."""
    req = urllib.request.Request(API, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.load(r)
    a = next((x for x in d.get("assets") or [] if x.get("name") == ASSET), None)
    if not a or d.get("draft") or d.get("prerelease"):
        return None
    return {"tag": d.get("tag_name") or "", "url": a.get("browser_download_url") or "",
            "digest": a.get("digest") or "", "size": a.get("size") or 0}


def newer(info):
    return bool(info) and vtuple(info["tag"]) > vtuple(VERSION)


def allowed_url(u):
    return u.startswith(ALLOWED) or (os.environ.get("GHOST_UPDATE_API") and u.startswith("http://127.0.0.1:"))


def download(info, timeout=90):
    """Download next to the running exe and verify it; returns the new file's path."""
    if not allowed_url(info["url"]):
        raise ValueError("download address is not GitHub")
    if not info["digest"].startswith("sha256:"):
        raise ValueError("GitHub gave no checksum for the file")
    exe = sys.executable
    tmp = exe + ".new"
    h = hashlib.sha256()
    req = urllib.request.Request(info["url"], headers={"User-Agent": UA["User-Agent"]})
    with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
        while True:
            b = r.read(1 << 16)
            if not b:
                break
            h.update(b)
            f.write(b)
    ok = h.hexdigest() == info["digest"].split(":", 1)[1].lower()
    if not ok or (info["size"] and os.path.getsize(tmp) != info["size"]):
        os.remove(tmp)
        raise ValueError("download didn't match GitHub's checksum")
    return tmp


def swap_and_start(new_path):
    """Put the new exe where this one is and start it. The caller then exits."""
    exe = sys.executable
    old = exe + ".old"
    try:
        os.remove(old)
    except OSError:
        pass
    os.replace(exe, old)          # the running exe can be renamed...
    try:
        os.replace(new_path, exe) # ...so the new one can take its name (shortcuts keep working)
    except OSError:
        os.replace(old, exe)
        raise
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")   # the child unpacks its own files
    env.pop("_MEIPASS2", None)
    subprocess.Popen([exe, "--updated"], env=env, close_fds=True, cwd=os.path.dirname(exe),
                     creationflags=0x00000008 | 0x00000200)     # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP


def cleanup():
    """Remove the previous version left behind by an update (it was still running then)."""
    if not FROZEN:
        return
    for p in (sys.executable + ".old", sys.executable + ".new"):
        for _ in range(10):
            try:
                os.remove(p)
                break
            except FileNotFoundError:
                break
            except OSError:
                time.sleep(0.5)


def disabled(data_dir):
    return (not FROZEN) or "--no-update" in sys.argv or os.path.exists(os.path.join(data_dir, "no-auto-update.txt"))


def at_launch(data_dir):
    """Returns True when an update was started and this process should exit now."""
    if disabled(data_dir):
        return False
    try:
        info = latest()
        if not newer(info):
            return False
        swap_and_start(download(info))
        return True
    except Exception as e:
        state["status"] = f"update check failed: {e}"
        return False


def watch(data_dir, on_found):
    """Every few hours: if a newer release appears, tell the page (on_found) instead of restarting mid-flight."""
    if disabled(data_dir):
        return
    while True:
        time.sleep(CHECK_EVERY_S)
        try:
            info = latest()
            if newer(info) and (not state["available"] or state["available"]["tag"] != info["tag"]):
                state["available"] = info
                on_found(info)
        except Exception:
            pass


def apply_now():
    """The Update button: download, swap and start the new version. Returns an error text, or None (then exit)."""
    info = state["available"]
    if not info or state["busy"]:
        return "no update waiting"
    state["busy"] = True
    try:
        swap_and_start(download(info))
        return None
    except Exception as e:
        state["status"] = f"update failed: {e}"
        return state["status"]
    finally:
        state["busy"] = False
