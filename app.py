"""CRAFT//GHOST window. Run: py app.py, or GhostCraft.exe (starts the app's server too, unless one already runs)."""
import json, os, socket, sys, time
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

if not port_busy():
    server.start()
win = webview.create_window("CRAFT//GHOST", f"http://127.0.0.1:{server.PORT}/", x=geom["x"], y=geom["y"],
                            width=geom["w"], height=geom["h"], min_size=(720, 420), background_color="#0e1215")
win.events.moved += lambda *a: save()
win.events.resized += lambda *a: save()
win.events.closing += lambda: save()
win.events.closed += lambda: (server.E.stop.set(), server.gp.restart())   # never leave ghostprotocol.exe behind
webview.start()
sys.exit(0)
