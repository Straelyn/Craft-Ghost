"""CRAFT//GHOST window. Run: py app.py, or GhostCraft.exe (starts the app's server too, unless one already runs)."""
import json, os, socket, sys
import webview
import server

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
