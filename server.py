"""CRAFT//GHOST: tell it what to build; it refines, prints and assembles the whole chain, and lists the ore to mine.

Its own Ghost Protocol pairing (program "ghost-craft"), one persistent `ghostprotocol mcp` connection.
Light on the game: while idle it reads cargo + industry once every 30 s; while building, the engine's own reads
(one of each per 30 s round) feed the page. Serves the page on http://127.0.0.1:8775  (run: py server.py)
"""
import json, math, subprocess, threading, time, os, sys, glob, collections
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import engine as eng
import updater
from stats import StatBook
from version import VERSION

FROZEN = getattr(sys, "frozen", False)
RES = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "GhostCraft") if FROZEN \
    else os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "logs", "craft-app")
os.makedirs(DATA, exist_ok=True)
PROGRAM = os.environ.get("GHOST_CRAFT_PROGRAM") or "ghost-craft"
# observe: read cargo/recipes/nearby; industry: jobs; cargo: take piles, jettison leftovers; nav: fly to piles
SCOPES = "observe,industry,cargo,nav,ship"     # ship: Refuel all (load fuel into the tank)
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
PORT = int(os.environ.get("GHOST_CRAFT_PORT") or 8775)
IDLE_S = 30


def find_exe():
    """ghostprotocol.exe of the running game: each client writes registry/<client>.json with its install root."""
    env = os.environ.get("GHOSTPROTOCOL_EXE")
    if env and os.path.isfile(env):
        return env
    reg = os.environ.get("FRONTIER_CLIENT_API_REGISTRY") or os.path.join(
        os.environ.get("LOCALAPPDATA", ""), "frontier-client-api", "registry")
    best = None
    for f in glob.glob(os.path.join(reg, "*.json")):
        try:
            d = json.load(open(f, encoding="utf-8"))
            exe = os.path.join(d.get("root", ""), "bin64", "ghostprotocol.exe")
            if os.path.isfile(exe) and (best is None or d.get("heartbeat", 0) > best[0]):
                best = (d.get("heartbeat", 0), exe)
        except Exception:
            pass
    if best:
        return best[1]
    for root in (r"C:\CCP\EVE Frontier", os.path.expandvars(r"%ProgramFiles%\CCP\EVE Frontier")):
        for exe in glob.glob(os.path.join(root, "*", "bin64", "ghostprotocol.exe")):
            return exe
    return None


def _pid_alive(pid):
    """True while that process runs (Windows: open it and ask whether it has ended)."""
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x100000 | 0x1000, False, int(pid))   # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            return k.WaitForSingleObject(h, 0) == 0x102            # WAIT_TIMEOUT = still running
        finally:
            k.CloseHandle(h)
    except Exception:
        return True


game = {"pid": None, "seen": False}


def game_running():
    """The pid of a running game client (registry files can outlive a crash, so the pid is checked)."""
    reg = os.environ.get("FRONTIER_CLIENT_API_REGISTRY") or os.path.join(
        os.environ.get("LOCALAPPDATA", ""), "frontier-client-api", "registry")
    if game["pid"] and _pid_alive(game["pid"]):
        return game["pid"]
    game["pid"] = None
    for f in glob.glob(os.path.join(reg, "*.json")):
        try:
            pid = json.load(open(f, encoding="utf-8")).get("pid")
            if pid and _pid_alive(pid):
                game.update(pid=pid, seen=True)
                return pid
        except Exception:
            pass
    return None



class GP:
    def __init__(self):
        self.lock = threading.Lock()
        self.p = None
        self.n = 0
        self.unpaired = False
        self.started = 0

    def _start(self):
        exe = find_exe()
        if not exe:
            raise FileNotFoundError("game_not_found")
        self.started = time.time()
        self.unpaired = False
        self.p = subprocess.Popen([exe, "--program", PROGRAM] + pid_args() + ["mcp"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                  creationflags=NO_WINDOW)
        err = self.err = []
        p = self.p

        def drain():                  # keep the last lines it writes to stderr (and never let that pipe fill up)
            for line in p.stderr:
                err.append(line); del err[:-20]
        threading.Thread(target=drain, daemon=True).start()
        try:
            self._init_rpc()
        except RuntimeError:
            # A character that never paired this program: ghostprotocol exits at once with not_paired on stderr.
            for _ in range(20):
                if p.poll() is not None:
                    break
                time.sleep(0.05)
            time.sleep(0.1)
            if "not_paired" in "".join(err):
                self.unpaired = True
                self.p = None
                return
            raise

    def _init_rpc(self):
        self._rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                 "clientInfo": {"name": "craft", "version": "1"}})
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.p.stdin.flush()
        # An unpaired program is offered only Ghost Protocol's general tools, none of the game's commands
        # (calls then fail "unknown command").
        tools = (self._rpc("tools/list", {}).get("result") or {}).get("tools") or []
        self.unpaired = not any(t.get("name") == "list_industry" for t in tools)

    def _rpc(self, method, params):
        self.n += 1
        rid = self.n
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError("ghostprotocol closed")
            msg = json.loads(line)
            if msg.get("id") == rid:
                return msg

    def call(self, cmd, **args):
        with self.lock:
            for attempt in (1, 2):
                try:
                    if self.unpaired and time.time() - self.started < 10:   # look again only now and then
                        return {"code": "not_paired", "message": REASONS["not_paired"]}
                    if self.unpaired or self.p is None or self.p.poll() is not None:
                        self.restart_nolock(); self._start()
                    if self.unpaired:
                        return {"code": "not_paired", "message": REASONS["not_paired"]}
                    msg = self._rpc("tools/call", {"name": cmd, "arguments": args})
                    if "error" in msg:
                        return plain_error(dict(msg["error"]))
                    res = msg["result"]
                    text = "".join(c.get("text", "") for c in res.get("content", []))
                    try:
                        out = json.loads(text)
                    except Exception:
                        out = {"code": "error" if res.get("isError") else "text", "message": text[:300]}
                    if res.get("isError") and isinstance(out, dict):
                        out.setdefault("code", "error")
                    return plain_error(out)
                except Exception as e:
                    try:
                        self.p.kill()
                    except Exception:
                        pass
                    self.p = None
                    if attempt == 2:
                        if str(e) == "game_not_found":
                            return {"code": "game_not_found", "message": REASONS["game_not_found"]}
                        return {"code": "offline", "message": str(e)[:200]}

    def restart_nolock(self):
        try:
            self.p and self.p.kill()
        except Exception:
            pass
        self.p = None

    def restart(self):
        with self.lock:
            self.restart_nolock()


REASONS = {
    "not_paired": "not paired with the game yet: press Pair, then click Allow in the game",
    "game_not_found": "EVE Frontier isn't running, or Ghost Protocol is off (game Settings > GHOST PROTOCOL > Allow external programs)",
}


def plain_error(out):
    """Turn Ghost Protocol's error shapes into {code, message} with the game's reason up front."""
    if not isinstance(out, dict) or "code" not in out:
        return out
    det = (out.get("data") or {}).get("detail") or {}
    reason = det.get("game_reason") or det.get("reason") or (out.get("data") or {}).get("code") or out.get("code")
    if isinstance(reason, int):
        reason = "error"
    out = {"code": str(reason), "message": REASONS.get(str(reason), out.get("message") or "")}
    if det: out["detail"] = det
    return out


gp = GP()
pairing = {"running": False, "status": "", "need": False}


# ---------- several game clients: a button per logged-in character ----------
CHAR_FILE = os.path.join(DATA, "character.txt")   # the character you picked last
client = {"pid": None, "name": None, "list": [], "t": 0}


def clients():
    """Running game clients from the registry (pid checked, since a crash can leave its file), oldest first."""
    if time.time() - client["t"] < 3:
        return client["list"]
    reg = os.environ.get("FRONTIER_CLIENT_API_REGISTRY") or os.path.join(
        os.environ.get("LOCALAPPDATA", ""), "frontier-client-api", "registry")
    out = []
    for f in glob.glob(os.path.join(reg, "*.json")):
        try:
            d = json.load(open(f, encoding="utf-8"))
            if d.get("pid") and _pid_alive(d["pid"]):
                out.append({"pid": int(d["pid"]), "name": d.get("character_name") or f"client {d['pid']}",
                            "started": d.get("started_at") or 0})
        except Exception:
            pass
    out.sort(key=lambda c: c["started"])
    client.update(list=[{"pid": c["pid"], "name": c["name"]} for c in out], t=time.time())
    return client["list"]


def pick_client():
    """Keep following the chosen character; if it logged off, take the one you used last, else the first."""
    cl = clients()
    if any(c["pid"] == client["pid"] for c in cl):
        return
    want = None
    try:
        want = open(CHAR_FILE, encoding="utf-8").read().strip().lower()
    except Exception:
        pass
    pick = next((c for c in cl if want and c["name"].lower() == want), None) or (cl[0] if cl else None)
    switch_client(pick["pid"] if pick else None, save=False)


def switch_client(pid, save=True):
    """Point Ghost Protocol at another client and forget the old ship's facilities, hold and plan."""
    c = next((c for c in clients() if c["pid"] == pid), None)
    if pid is not None and not c:
        return {"code": "no_client", "message": "that game client is not running any more"}
    if pid == client["pid"]:
        return {"client": pid}
    client.update(pid=pid, name=c["name"] if c else None)
    if save and c:
        with open(CHAR_FILE, "w", encoding="utf-8") as f:
            f.write(c["name"])
    try:
        E.stop.set()                  # a task on the old client can't go on
    except NameError:
        pass
    gp.restart()
    try:
        work.update(loaded=False, plan=None, shopping=None)
        view.update(cargo=None, jobs=[], t=0, error=None, system=None, warn=None)
    except NameError:
        pass                          # first pick, before the engine exists
    return {"client": pid}


def pid_args():
    return ["--pid", str(client["pid"])] if client["pid"] else []


sys_names = {}            # solar_system_id -> name (list_landmarks gives it; once per system)


def system_name(sysid):
    if not sysid:
        return None
    if sysid not in sys_names:
        r = gp.call("list_landmarks", kind="sun")
        if not r.get("solar_system_name"):
            return None
        sys_names[sysid] = r["solar_system_name"]
    return sys_names[sysid]


def pair():
    """Ask the game to pair this app (the player clicks Allow in the game)."""
    pairing.update(running=True, status="waiting for you to click Allow in the game…")
    try:
        exe = find_exe()
        if not exe:
            pairing["status"] = REASONS["game_not_found"]; return
        p = subprocess.run([exe, "--program", PROGRAM] + pid_args() + ["pair", "--scopes", SCOPES], capture_output=True, text=True,
                           timeout=300, creationflags=NO_WINDOW)
        out = (p.stdout or "") + (p.stderr or "")
        if '"scopes"' in out and p.returncode == 0:
            pairing["status"] = "paired"; pairing["need"] = False
            gp.restart(); ensure_loaded(force=True)
        else:
            pairing["status"] = "pairing failed: " + out.strip()[:200]
    except subprocess.TimeoutExpired:
        pairing["status"] = "pairing timed out: press Pair again"
    except Exception as e:
        pairing["status"] = f"pairing failed: {e}"
    finally:
        pairing["running"] = False


# ---------- settings + queue (kept between runs) ----------
SETTINGS_FILE = os.path.join(DATA, "settings.json")
settings = {"skip": [], "keep": False, "minutes": 240, "queue": []}     # queue = [{"name", "qty"}]
try:
    settings.update(json.load(open(SETTINGS_FILE, encoding="utf-8")))
except Exception:
    pass
_left = settings.pop("resume", None)      # closed in the middle of a build: go on with what was still to make
if _left and [q["name"] for q in settings["queue"]] == _left.get("names"): settings["queue"] = _left["queue"]


def save_settings():
    json.dump(settings, open(SETTINGS_FILE, "w", encoding="utf-8"), indent=1)


# ---------- engine + what the page shows ----------
logbuf = collections.deque(maxlen=400)
LOG_FILE = os.path.join(DATA, "craft.log")


def log(msg):
    if "This program is not allowed" in msg:
        pairing["need"] = True          # an older pairing lacks a scope: offer Pair again (it asks for all of them)
    line = time.strftime("%H:%M:%S ") + msg
    logbuf.append(line)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f: f.write(line + "\n")
    except Exception:
        pass


view = {"cargo": None, "jobs": [], "t": 0, "error": None, "system": None, "warn": None}
POWER_OFF = "ship is powered off, so its facilities are offline: plans work, power up to build"


ENDS = {}     # (module, job id) -> when the job ends (epoch s), fixed at the first read that saw it


def on_read(cargo=None, jobs=None):
    if cargo is not None: view["cargo"] = cargo
    if jobs is not None:
        view["jobs"] = jobs; now = time.time(); live = set()
        for m in jobs:
            j = m.get("job") or {}
            if j.get("seconds_left") is not None and j.get("state") != "ready":
                k = (m.get("module_id"), j.get("job_id")); live.add(k)
                ENDS.setdefault(k, now + float(j["seconds_left"]))   # the page counts down from this on its own
        for k in [k for k in ENDS if k not in live]: ENDS.pop(k, None)
    view["t"] = time.time(); view["error"] = None


try:
    BOOK = StatBook(os.path.join(RES, "stats-data.json"))
except Exception as e:      # without it everything still builds, going by amount alone
    BOOK = None; log(f"no stat data ({e}): materials are picked by amount")
E = eng.Engine(gp.call, log, skip=settings["skip"], on_read=on_read, book=BOOK)
work = {"running": None, "item": None, "plan": None, "shopping": None, "msg": "", "loaded": False}
wlock = threading.Lock()


def ensure_loaded(force=False):
    if work["loaded"] and not force: return True
    if not work["running"]: E.stop.clear()     # a Stop (or picking a character) from before must not end this read
    E.skip = {int(s) for s in settings["skip"]}
    try:
        ok = E.load()
    except Exception as e:
        view["error"] = str(e) or f"reading the recipes ended early ({type(e).__name__})"; return False
    if ok: queue_to_runs()
    work["loaded"] = ok
    if not ok: view["error"] = "no industry facilities fitted (or the game isn't paired)"
    view["warn"] = POWER_OFF if ok and E.all_offline() else None
    return ok


def queue_rids():
    """settings.queue -> [(rid, amount to make)], or raise ValueError naming the entry that isn't buildable.
    The queue counts runs (fuel: kg); the engine wants how much to make."""
    out = []
    for q in settings["queue"]:
        if q["name"] in eng.OPEN_ALL: out.append((eng.OPEN_ALL[q["name"]], 0)); continue
        rid, n = E.find_target(q["name"]), max(1, int(q.get("qty") or 1))
        out.append((rid, n if E.by_kg(rid) else n * E.REC[rid]["outputs_per_run"][0]["per_run"]))
    return out


def queue_to_runs():
    """Once: a queue saved by v1.2.32 or older counted units, so turn those into runs (50 Coolant -> 5)."""
    if settings.get("queue_unit") == "runs": return
    for q in settings["queue"]:
        try: rid = E.find_target(q["name"])
        except Exception: continue
        if not E.by_kg(rid): q["qty"] = max(1, math.ceil(int(q.get("qty") or 1) / E.REC[rid]["outputs_per_run"][0]["per_run"] - 1e-9))
    settings["queue_unit"] = "runs"; save_settings()


def queue_opens():
    """Indexes of the open-ended queue entries: made for as long as there is material and time."""
    return [n for n, q in enumerate(settings["queue"]) if q.get("open")]


def queue_goals():
    """The stats picked for each queue entry: [{stat: 1 wanted / 3 top priority}]."""
    return [dict(q.get("goals") or {}) for q in settings["queue"]]


def progress():
    """Per queue entry: how much of each direct input is in the hold (and on the way from running/ready jobs).
    The bar is the weakest input: that's what the item still waits on. Uses the last reads only."""
    have = E.last_have or {}
    pend = {}
    for m in view["jobs"]:
        for x in ((m.get("job") or {}).get("makes") or []): pend[x["type_name"]] = pend.get(x["type_name"], 0) + x["quantity"]
    out = []
    for q in settings["queue"]:
        try: rid = None if q.get("open") else E.find_target(q["name"])
        except Exception: rid = None
        if rid is None: out.append(None); continue
        qty = max(1, int(q.get("qty") or 1)); r = E.REC[rid]
        parts = []
        for inp in r["inputs_per_run"]:
            need = inp["per_run"] * (E.runs_for(rid, qty) if E.by_kg(rid) else qty)
            names = [inp["name"]] if inp.get("type_id") else [t["type_name"] for t in inp.get("qualifying_types", [])]
            h = sum(have.get(n, 0) for n in names); p = sum(pend.get(n, 0) for n in names)
            parts.append({"name": inp["name"].replace("Any item carrying · ", "any "), "have": h, "pend": p, "need": need})
        weakest = min(parts, key=lambda x: x["have"] / x["need"] if x["need"] else 1) if parts else None
        f = lambda x: min(1.0, x / weakest["need"]) if weakest and weakest["need"] else 1.0
        out.append({"pct": f(weakest["have"]) if weakest else 1.0, "pend_pct": f(weakest["have"] + weakest["pend"]) if weakest else 1.0,
                    "label": weakest["name"] if weakest else "", "parts": parts})
    return out


def run(kind, fn):
    """One task at a time (build queue, plan, scoop) in the background."""
    with wlock:
        if work["running"]: return {"code": "busy", "message": f"{work['running']} is running: Stop it first"}
        work["running"] = kind; E.stop.clear()

    def go():
        work["last"] = None
        try:
            r = fn()
            work["last"] = r if isinstance(r, dict) else {"text": f"{kind} done", "cls": "good"}
        except eng.Stopped:
            log("stopped"); gp.call("stop") if kind == "scoop" else None
            work["last"] = {"text": f"{kind} stopped", "cls": ""}
        except Exception as e:
            log(f"{kind} failed: {e}")
            work["last"] = {"text": f"{kind} failed: {e}"[:140], "cls": "bad"}
        finally:
            work["running"] = None; work["item"] = None
    threading.Thread(target=go, daemon=True).start()
    return {"started": kind}


def fresh():
    """Loaded, and for the facilities the ship has now (it may have merged, detached or been swapped since)."""
    return ensure_loaded(force=bool(work["loaded"] and E.moved()))


def do_plan():
    if not fresh(): raise RuntimeError(view["error"])
    P = E.plan_queue(queue_rids(), queue_goals(), queue_opens()); E.progs = {}
    work["plan"], work["shopping"] = P, P["shopping"]
    log(f"planned {len(P['items'])} item(s); " + (f"{len(P['shopping']['ores'])} ore(s) to mine" if P["shopping"]["ores"] else "nothing to mine"))


def do_max(i, name):
    """The Max button: set a by-the-kg queue entry to everything the hold can make."""
    if not fresh(): raise RuntimeError(view["error"])
    q = settings["queue"]
    same = lambda: i < len(settings["queue"]) and settings["queue"][i]["name"] == name
    if not (0 <= i and same()): raise RuntimeError("the queue changed, press Max again")
    rids = queue_rids(); rid = rids[i][0]
    if not E.by_kg(rid): raise RuntimeError(f"{name} is not made by the kg")
    kg, more, steps = E.max_kg(rid, [r for n, r in enumerate(rids[:i]) if n not in queue_opens()])
    extra = f"{more:,} kg if it first makes " + ", ".join(f"{E.REC[r]['name']} ×{n}" for _, r, n in steps[:4]) if more else ""
    if kg < 1: return {"text": f"nothing ready for {name}" + (f"; {extra}" if more else ": you don't carry enough for one run"), "cls": "bad"}
    if settings["queue"] is not q or not same(): return {"text": "the queue changed, press Max again", "cls": "bad"}
    q[i]["qty"] = min(9_999_999, kg); save_settings(); work["plan"] = None
    return {"text": f"max {name}: {q[i]['qty']:,} kg from what you carry"
            + (f" ({extra}: type that amount for it)" if more else ""), "cls": "good"}


def still_to_make(queue, q, running):
    """The queue without what the build made (running: or has in a facility now). q = its [(rid, amount)]."""
    out = []
    for n, x in enumerate(queue):
        if x.get("open"): out.append(x); continue      # stays until it is taken off
        if (E.progs.get(n) or {}).get("finished"): continue
        per = 1 if E.by_kg(q[n][0]) else E.REC[q[n][0]]["outputs_per_run"][0]["per_run"]
        left = x["qty"] - int(E.counted(n, running) / per + 1e-6) if n in E.progs else x["qty"]
        if left >= 1: out.append(dict(x, qty=left))
    return out


def do_build():
    if not ensure_loaded(force=True): raise RuntimeError(view["error"])     # fresh: the ship may have powered up
    if E.all_offline(): raise RuntimeError(POWER_OFF)
    q, goals, opens = queue_rids(), queue_goals(), queue_opens()
    if not q: log("the queue is empty"); return {"text": "the queue is empty", "cls": "bad"}
    P = E.plan_queue(q, goals, opens)        # the Plan tab's checklist for this build, against the hold as it is now
    E.progs = {}; work["plan"], work["shopping"] = P, P["shopping"]
    names = [x["name"] for x in settings["queue"]]
    E.settled = set(settings.get("settled") or [])
    def on_made():      # in case the app is closed in the middle of a build
        if [x["name"] for x in settings["queue"]] == names:
            settings["resume"] = {"names": names, "queue": still_to_make(settings["queue"], q, False)}; save_settings()
    E.on_made = on_made
    try:
        done = E.run_queue(q, float(settings["minutes"]), bool(settings["keep"]), on_item=lambda n: work.update(item=n), goals=goals, opens=opens)
    finally:   # stopped or not: what is made or being made comes off the queue, so building again never makes it twice
        E.on_made = lambda: None; settings.pop("resume", None)
        if [x["name"] for x in settings["queue"]] == names:
            settings["queue"] = still_to_make(settings["queue"], q, True)
            settings["settled"] = [E._job[m]["job_id"] for p in E.progs.values() for m in p["jobs"] if (E._job.get(m) or {}).get("job_id")]
        save_settings()
    if E.last_shopping: work["shopping"] = E.last_shopping
    if done >= len(q): return {"text": "time is up: open-ended work stopped" if opens else "queue built", "cls": "good"}
    if E.last_shopping: return {"text": "stuck: short of materials, see Shopping list. Build queue again once you have them", "cls": "bad"}
    return {"text": "build ended before the queue was done: see Log", "cls": "bad"}


def idle_poll():
    """While nothing runs, refresh cargo + jobs every IDLE_S (the engine feeds them while it works)."""
    while True:
        pick_client()
        if not work["running"] and time.time() - view["t"] >= IDLE_S:
            try:
                sh = gp.call("get_ship_state")
                if sh.get("solar_system_id"):
                    view["system"] = system_name(sh["solar_system_id"])
                r = gp.call("list_industry")
                if r.get("code"):
                    view["error"] = r.get("message") or r["code"]; view["t"] = time.time()
                else:
                    on_read(jobs=r.get("modules", []))
                    E.read_cargo()
                    if not work["loaded"] or view["warn"]: ensure_loaded(force=True)   # notice a power-up
            except Exception as e:
                view["error"] = str(e); view["t"] = time.time()
        time.sleep(2)


def plan_view():
    """The plan with each step's progress: the Plan tab checks steps off while the queue is built."""
    P = work["plan"]
    if not P: return None
    items = []
    for n, it in enumerate(P["items"]):
        pr = E.progs.get(n) or {}
        items.append(dict(it, steps=E.steps_view(it["steps"], n), started=bool(pr), finished=bool(pr.get("finished")),
                          missing=it["missing"] if pr.get("missing") is None else pr["missing"]))
    return {"t": P["t"], "items": items}


def jobs_view():
    out = []
    for m in view["jobs"]:
        j = m.get("job") or {}
        out.append({"module_id": m.get("module_id"), "name": m.get("name") or m.get("type_name"), "type": m.get("type_name"),
                    "parked": int(m.get("module_id") or 0) in E.skip, "state": j.get("state") or "idle",
                    "recipe": j.get("recipe"), "left": j.get("seconds_left"),
                    "ends": ENDS.get((m.get("module_id"), j.get("job_id"))),
                    "makes": ", ".join(f"{x['quantity']:,.0f} {x['type_name']}" for x in (j.get("makes") or [])[:2])})
    return out


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/state":
            return self._send(200, json.dumps({
                "program": PROGRAM, "pairing": pairing, "error": view["error"], "cargo": view["cargo"], "t": view["t"],
                "jobs": jobs_view(), "running": work["running"], "last": work.get("last"), "progress": progress() if work["loaded"] else [], "waiting": E.waiting if work["running"] == "build" else None, "item": work["item"], "loaded": work["loaded"], "recipes": getattr(E, "rev", None),
                "queue": settings["queue"], "keep": settings["keep"], "minutes": settings["minutes"],
                "plan": plan_view(), "shopping": (E.last_shopping if E.waiting and E.last_shopping else work["shopping"]), "log": list(logbuf)[-200:],
                "version": VERSION, "update": (updater.state["available"] or {}).get("tag"),
                "clients": clients(), "client": client["pid"], "system": view["system"], "warn": view["warn"]}))
        if path == "/targets":
            if not ensure_loaded(): return self._send(200, json.dumps({"code": "not_loaded", "message": view["error"], "targets": []}))
            return self._send(200, json.dumps({"targets": E.targets()}))
        if path in ("/", "/index.html"):
            with open(os.path.join(RES, "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        self._send(404, "{}")

    def do_POST(self):
        if self.path != "/act":
            return self._send(404, "{}")
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except Exception:
            return self._send(400, json.dumps({"code": "bad_json"}))
        cmd = req.get("cmd")
        r = {"code": "unknown"}
        if cmd == "client":
            if work["running"]:
                r = {"code": "busy", "message": f"{work['running']} is running: Stop it first"}
            else:
                try:
                    r = switch_client(int(req.get("pid")))
                except (TypeError, ValueError):
                    r = {"code": "bad_pid"}
        elif cmd == "pair":
            if not pairing["running"]: threading.Thread(target=pair, daemon=True).start()
            r = {"started": True}
        elif cmd == "queue_set":
            q = []
            for x in (req.get("queue") or [])[:50]:
                n = str(x.get("name") or "").strip()
                if not n: continue
                q.append({"name": n, "qty": max(1, min(9_999_999 if n in eng.KG_TARGETS else 9999, int(x.get("qty") or 1)))})
                g = x.get("goals") if isinstance(x.get("goals"), dict) else {}
                g = {str(k)[:80]: 3 if v == 3 else 1 for k, v in list(g.items())[:20] if v in (1, 3)}
                if g: q[-1]["goals"] = g
                if x.get("open") or n in eng.OPEN_ALL: q[-1]["open"] = True
            settings["queue"] = q; save_settings()
            if work["running"] != "build": work["plan"] = None     # a running build keeps its checklist
            r = {"queue": q}
        elif cmd == "options":
            if "keep" in req: settings["keep"] = bool(req["keep"])
            if "minutes" in req: settings["minutes"] = max(5, min(1440, float(req["minutes"])))
            save_settings(); r = {"keep": settings["keep"], "minutes": settings["minutes"]}
        elif cmd == "park":     # leave a facility alone (something parked in it) or use it again
            mid = int(req.get("module_id")); s = set(settings["skip"])
            s.add(mid) if req.get("on") else s.discard(mid)
            settings["skip"] = sorted(s); save_settings()
            if not work["running"]: ensure_loaded(force=True)
            r = {"skip": settings["skip"], "note": "applies to the next build" if work["running"] else ""}
        elif cmd == "plan":
            r = run("plan", do_plan)
        elif cmd == "max":
            r = run("max", lambda: do_max(int(req.get("i")), str(req.get("name") or "")))
        elif cmd == "build":
            r = run("build", do_build)
        elif cmd == "scoop":
            rng = eng.parse_range(req.get("range") or "2.5k")
            r = run("scoop", lambda: E.scoop(max(500, min(50000, rng))))
        elif cmd == "refuel":
            r = run("refuel", E.refuel_all)
        elif cmd == "stop":
            E.stop.set(); r = {"stopping": work["running"]}
        elif cmd == "reload":
            r = {"loaded": ensure_loaded(force=True), "error": view["error"]}
        elif cmd == "refresh":
            view["t"] = 0; r = {"ok": True}
        elif cmd == "update":   # the Update button: never mid-task; on success the new exe starts and this one exits
            if work["running"]:
                r = {"error": f"stop the {work['running']} first"}
            else:
                err = updater.apply_now()
                r = {"error": err} if err else {"ok": True}
                if not err:
                    threading.Timer(0.5, lambda: (E.stop.set(), gp.restart(), os._exit(0))).start()
        self._send(200, json.dumps(r))


def start():
    threading.Thread(target=idle_poll, daemon=True).start()
    threading.Thread(target=updater.watch, daemon=True, args=(DATA, lambda info: log(f"update {info['tag']} is on GitHub: click Update"))).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


if __name__ == "__main__":
    start()
    print(f"CRAFT//GHOST on http://127.0.0.1:{PORT}  (Ctrl+C to stop)", flush=True)
    try:
        while True: time.sleep(1)
    except KeyboardInterrupt:
        gp.restart(); sys.exit(0)
