"""CRAFT//GHOST window. Run: py app.py, or GhostCraft.exe (starts the app's server too, unless one already runs)."""
import json, os, socket, subprocess, sys, threading, time
import webview
import server
import updater

GEOM = os.path.join(server.DATA, "window.json")
geom = {"x": 80, "y": 80, "w": 980, "h": 640}
try:
    geom.update(json.load(open(GEOM)))
except Exception:
    pass
if geom["x"] < -5000 or geom["y"] < -5000:      # saved while minimized
    geom.update(x=80, y=80)


def save():
    try:
        if win.x > -5000 and win.y > -5000:
            geom.update(x=win.x, y=win.y, w=win.width, h=win.height)
            json.dump(geom, open(GEOM, "w"))
    except Exception:
        pass


SHORTCUT_NOTE = os.path.join(server.DATA, "desktop-shortcut.json")


def desktop_shortcut():
    """First run of the exe: put CRAFT GHOST on the desktop. Once per exe location: if the player deletes it, it stays gone,
    but an exe in a new place (a fresh download) makes or re-points it."""
    if not getattr(sys, "frozen", False):
        return
    exe = sys.executable
    try:
        note = json.load(open(SHORTCUT_NOTE))
    except Exception:
        note = {}
    if note.get("done") and note.get("target") == exe:
        return      # this exe already made one: if the player deleted it, it stays gone
    ps = ("$d=[Environment]::GetFolderPath('Desktop');$p=Join-Path $d 'CRAFT GHOST.lnk';"
          "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($p);"
          "$s.TargetPath=$env:GC_EXE;$s.WorkingDirectory=(Split-Path $env:GC_EXE);$s.IconLocation=$env:GC_EXE+',0';"
          "$s.Description='CRAFT//GHOST industry helper';$s.Save();Write-Output $p")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             env=dict(os.environ, GC_EXE=exe), capture_output=True, text=True, timeout=30,
                             creationflags=0x08000000).stdout.strip()
        if out:
            json.dump({"done": True, "target": exe, "lnk": out}, open(SHORTCUT_NOTE, "w"))
    except Exception:
        pass


def port_busy():
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", server.PORT)) == 0


updater.cleanup()
if "--updated" in sys.argv:
    for _ in range(60):           # the old version is closing: wait for it to let go of the port
        if not port_busy():
            break
        time.sleep(0.25)
elif not port_busy() and updater.at_launch(server.DATA):
    os._exit(0)                   # the new version is starting in our place

threading.Thread(target=desktop_shortcut, daemon=True).start()

if not port_busy():
    server.start()
win = webview.create_window("CRAFT//GHOST", f"http://127.0.0.1:{server.PORT}/", x=geom["x"], y=geom["y"],
                            width=geom["w"], height=geom["h"], min_size=(560, 380), background_color="#0e1215")
win.events.moved += lambda *a: save()
win.events.resized += lambda *a: save()
win.events.closing += lambda: save()
win.events.closed += lambda: (server.E.stop.set(), server.gp.restart())   # never leave ghostprotocol.exe behind
webview.start()
sys.exit(0)
