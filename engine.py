"""CRAFT//GHOST engine: tell it what you want, it works out the whole chain and builds the best version.

Used by the app (server.py) and by the command line (ghost-protocol/craft.py). It only talks to the game through
the `call(cmd, **args)` it is given (Ghost Protocol), and keeps reads light: one cargo read + one industry read per
round, rounds 30 s apart (faster polling made the game stutter).

Every round of a build:
  1. collect finished jobs
  2. plan from what is in cargo + what running jobs will make: target -> parts -> materials -> ore
  3. start every step that can run now on an idle facility, deepest first (refining before printing),
     picking the best input stacks by preview (always build the best version)
  4. stop when the target is in cargo, or when nothing can move and ore is missing (it says which)
When a collect is refused for room, leftovers nobody in the plan needs (Olivine, Pyroxene...) go into ONE can.
"""
import copy, json, math, re, time, threading, zlib

FAC_TYPES = ("Emergency Printer", "Emergency Processor", "Assembler", "Emergency Assembler", "Printer", "Matter Processor")
JUNK = ("Olivine", "Pyroxene", "Iron sulfide", "Serpentine", "Silica", "Salts", "Chromite-spinel")
ROUND_S = 30
STACK_CAP = 64        # a job counts at most this many stacks of one input (the game ignores the smallest past it)
BATCH = 10            # prints/assemblies wait for at least this many runs while their input is still being refined
TAKE_M = 2200          # take (the harpoon) reaches about this far; fly closer to anything beyond it
POCKET = "pockets inside other rocks (find with the Analyzer)"
# Which rocks hold each regolith (from the game's type data, Cycle 8).
ROCKS = {"Bloom": "Ingot", "Brimstone": "Murk", "Pyroxenite": "Spar, Rind", "Fieldstone": "Flint, Spall",
         "Bitumen": "Pitch, Tinder", "Peridotite": "Marrow", "Greenstone": "Mire, Scale", "Basalt": "Glaze",
         "Inkstone": "Bone, Char, Ember, Grist, Soot",
         "Noble": POCKET, "Clinker": POCKET, "Hoarfrost": POCKET, "Floe": POCKET}
# The other regoliths come as a smaller part of these rocks, biggest share first (the rocks' in-game Regoliths tab).
PART_OF = {"Adamant": "Grist, Char, Flint, Mire, Bone, Ember, Scale, Soot, Spall", "Lampblack": "Pitch, Grist, Char, Mire, Bone, Ember, Scale, Soot",
           "Ochre": "Char, Mire, Scale, Rind, Marrow, Glaze", "Evaporite": "Scale, Mire", "Noble": "Ingot", "Clinker": "Ingot, Marrow, Flint, Spar",
           "Hoarfrost": "Tinder, Pitch, Grist", "Floe": "Tinder, Pitch, Grist"}


def ore_tier(ore):
    """2 = a rock is mostly this, 1 = a regolith that comes as a part of rocks, 0 = loot (salvage, stacks): nothing you can go and mine."""
    if ore == CRUDE or ROCKS.get(ore, POCKET) != POCKET: return 2
    return 1 if ore in ROCKS or ore in PART_OF else 0


def found_in(ore):
    if ore == CRUDE: return "rifts"
    if ore in PART_OF: return "small part of " + PART_OF[ore] + (", or " + POCKET if ore in ROCKS else "")
    return ROCKS.get(ore, "loot: salvage, wrecks")


class Ref(list):
    """The refines that give a missing material [(amount per ore unit, recipe, ore, material, rift note)], plus the other
    materials the input takes, best first: others = [(material, short, Ref, stat changes against the planned one)]."""
    others = ()


# Outputs whose amount depends on the rock the ore came from, and can be nothing (game data, recipeoutputyield*).
VARIES = {"Brimstone": ("Chromite-spinel", "Copper"), "Bloom": ("Schreibersite", "Tetrataenite"), "Noble": ("Platinoids",),
          "Clinker": ("Schreibersite", "Tetrataenite"), "Greenstone": ("Salts",), "Pyroxenite": ("Silica",),
          "Inkstone": ("Chromite-spinel",), "Ochre": ("Chromite-spinel",), "Peridotite": ("Chromite-spinel",)}
# Crude Matter splits one amount between its three outputs, by the rift it came from. Typical share of the listed amount,
# for ore not in the hold yet (what is in the hold gets the game's own preview). Brine is a trace: 1-3 kg per run.
CRUDE = "Crude Matter"
CRUDE_SHARE = {"C-Fuel": 0.73, "C-Salt": 0.2, "Brine": 0.00008}
# What the rift must be like for its salt/brine to carry a trait (non-locality 0.44 is reached at about age 30; estimate).
RIFT_FOR = {"Entanglement": "rift age about 30 or more", "Nonlocal Coherence": "rift age about 30 or more and texture 50+",
            "Mirror Inertia": "rift texture under 50"}


# Fuels are queued by the kg: {name: what the - and + buttons change it by}. C-Fuel is refined (its recipe's first output).
KG_TARGETS = {"C-Fuel": 10000, "D-Fuel": 1000}


# Queue entries without a recipe of their own, always open-ended: refine whatever of this comes into the hold.
OPEN_ALL = {"Refine all ore": "ore", "Refine all salvage": "salvage"}
SETTLE_S, GROW_S = 60, 300      # open-ended: while more keeps coming in, wait this long for a pause / at most, so jobs aren't tiny


class Stopped(Exception):
    pass


def parse_range(x):
    x = str(x).strip().lower().replace("km", "k").replace(" ", "")
    return float(x[:-1]) * 1000 if x.endswith("k") else float(x)


def parse_target(t):
    """'Thruster x2', '2x Thruster', '2 Thruster' -> (name, 2); 'Thruster' -> (name, None)."""
    t = t.strip()
    m = re.match(r"^(.*?)\s*[xX×]\s*(\d+)$", t)
    if m: return m.group(1), int(m.group(2))
    m = re.match(r"^(\d+)\s*[xX×]?\s+(.*)$", t) or re.match(r"^(\d+)[xX×](.*)$", t)
    if m: return m.group(2).strip(), int(m.group(1))
    return t, None


def is_pile(o):
    """Loose things take picks up: ore piles (Asteroid/Commodity category, not whole rocks) and salvage.
    Jet cans and wrecks are left alone (they are looted, and your own cans hold leftovers dropped on purpose)."""
    cat, grp = o.get("category_name"), o.get("group_name")
    if cat in ("Asteroid", "Commodity") and grp not in ("Asteroid", "Cuttable Container Debris", "Rift"):
        return True
    return grp in ("Salvage", "Salvageable Debris") or "salvage" in (o.get("type_name") or "").lower()


def tidy(m, cap=1500):
    """A game message for the log: lists of stack ids shrink to a count, so the reason after them isn't cut off."""
    m = re.sub(r"\[?\d{9,}(?:\s*,\s*\d{9,})+\]?", lambda x: f"({len(re.findall(r'\d{9,}', x.group(0)))} stacks)", str(m))
    return m if len(m) <= cap else m[:cap] + " …"


def out_of_reach(r):
    """The game puts this facility too far from the cargo. Seen 2026-12-24 on modules of the ship itself after its root
    Section was changed: every job is refused and a finished one can't be collected, however much room the hold has."""
    s = json.dumps(r)
    return "OutOfRange" in s or '"too_far"' in s


class Engine:
    def __init__(self, call, log=print, skip=(), on_read=None, book=None):
        self.call, self.log = call, log
        self.skip = {int(s) for s in skip}          # facilities left alone (something parked in them)
        self.on_read = on_read or (lambda **kw: None)   # the app shows the engine's own reads (no extra polling)
        self.stop = threading.Event()
        self.status = ""
        self.FAC, self.REC, self.MAKES, self.NAMES = {}, {}, {}, {}
        self._vol = {}
        self.OFF = set()
        self.far, self.far_job = set(), set()   # facilities the game says are out of reach: for starts / holding a job we can't collect
        self._collect_msg = {}                  # facility -> the last collect refusal said, so it is said once
        self.last_have = {}
        self.capped, self.plan_have = set(), {}
        self.waiting = None   # "waiting for materials" while a build is stuck but still watching the hold
        self._nocover = {}    # recipe -> what its inputs held when the game said they cover not even one run
        self._seen = {}       # (recipe, input, stack id) -> preview stats of that stack alone
        self._elig = {}       # (recipe, input name) -> {"seen": stack ids of its materials, "ok": the ones the recipe lists}
        self._ore = {}        # (refine recipe, ore stack ids) -> what the game says one run of them gives (ore_out)
        self._job_lost = {}   # facility -> (recipe, {material: traits it comes out without}) for refines started here
        self._pend_lost = []  # the same for the jobs running now: [(material, amount, traits missing)]
        self.want_ore = {}    # refine recipe -> ore stack ids the last plan chose, in order
        self.statbook = book  # stats.StatBook: what each material does to a finished item's stats (None: go by amount alone)
        self.goal = (None, {})      # (item being planned or built, {stat: weight} picked for it; none picked = all count the same)
        self.want_type = {}   # (recipe, input name) -> the material the last plan chose for it, where that changes the item's stats
        self.better = []      # better materials than the ones the last plan uses (the Plan tab warns about them)
        self.items = []
        self.progs = {}       # queue index -> live progress of that item's steps (see new_prog), for the Plan tab
        self.prog = self.new_prog()
        self.queue, self.goals, self.at = [], None, 0      # what run_queue is building, and which item is the current one
        self.room, self.no_ahead = (0, 0), False           # hold (free, capacity) m3; no work ahead after the hold ran full
        self._job = {}        # facility -> the last job seen in it
        self._began = {}      # facility -> when a job was last started in it
        self.settled = set()  # job ids already taken off the queue when a build was stopped
        self.open = ()        # queue indexes that are open-ended: made from what is left over until the time is up
        self._grow = {}       # open-ended item -> (runs possible, when that last grew, when it began to grow)
        self.on_made = lambda: None      # told whenever a queue item's own job was collected
        self.only = None      # {stack id: amount} pick_best may use when it works ahead (the rest is kept for earlier items)

    # ---------- what each plan step has done so far (the Plan tab checks steps off from this) ----------
    @staticmethod
    def new_prog():
        """done/left: {recipe: runs}; jobs: {facility: (recipe, runs)} started here and not collected yet.
        left is None until the first round has planned against the real hold; missing is that round's shortfall."""
        return {"done": {}, "left": None, "jobs": {}, "missing": None, "finished": False, "made": 0}

    def owner(self, mod):
        """The queue item whose job runs in this facility (later items get jobs too, see ahead), else the current one."""
        return next((p for p in self.progs.values() if mod in p["jobs"]), self.prog)

    def amount(self, mod_job, rid, k):
        """How much of a recipe's first output a job makes: what the game says, else runs x the listed amount."""
        n = self.out_name(rid)
        return sum(m["quantity"] for m in (mod_job or {}).get("makes", []) if m["type_name"] == n) or k * self.REC[rid]["outputs_per_run"][0]["per_run"]

    def counted(self, n, running=True):
        """How much of queue item n its own jobs have made (running: or are making). The hold is never counted: what is in it
        can be used, moved or stored while the build goes on."""
        p = self.progs.get(n) or self.new_prog()
        return p["made"] + (sum(self.amount(self._job.get(m), r, k) for m, (r, k) in p["jobs"].items() if r == self.queue[n][0] and m not in self.far_job) if running else 0)

    def adopt(self, J):
        """A running job that makes a queued item but isn't on the books (from before a restart, or a start whose reply got lost)
        counts for the first item that still needs it."""
        known = {m for p in self.progs.values() for m in p["jobs"]}
        for mod, j in J.items():
            if not j or mod in known or mod in self.skip or mod in self.far_job or j.get("job_id") in self.settled: continue
            for n in range(self.at, len(self.queue)):
                rid, qty = self.queue[n]
                if n in self.open: continue
                if j.get("recipe_id") == rid and not (self.progs.get(n) or {}).get("finished") and self.counted(n) < qty - 1e-6:
                    self.progs.setdefault(n, self.new_prog())["jobs"][mod] = (rid, j.get("runs") or 1); break

    def step_ended(self, mod, j=None):
        p = self.owner(mod); job = p["jobs"].pop(mod, None)
        if not job: return
        p["done"][job[0]] = p["done"].get(job[0], 0) + job[1]
        n = next((n for n, q in self.progs.items() if q is p), None)
        if n is not None and job[0] == self.queue[n][0]:      # the item itself, not a part for it
            p["made"] += self.amount(j or self._job.get(mod), *job); self.on_made()

    @staticmethod
    def merge_steps(steps):
        """The same recipe can be planned in several places: one line per recipe, at its deepest spot."""
        out = {}
        for d, rid, n in steps:
            a = out.get(rid, (0, 0)); out[rid] = (max(a[0], d), a[1] + n)
        return sorted(((d, rid, n) for rid, (d, n) in out.items()), key=lambda s: -s[0])

    def steps_view(self, planned, n):
        """One queue item's steps with their progress. planned = plan_queue's steps, n = its queue index.
        A step is done when the latest plan against the real hold needs no more runs of it and none are running."""
        pr = self.progs.get(n)
        if not pr or (pr["left"] is None and not pr["finished"]):
            return [dict(s, state="todo", done=0, running=0, total=s["runs"]) for s in planned]
        done, left = dict(pr["done"]), {} if pr["finished"] else dict(pr["left"] or {})
        busy = {}
        for rid, k in list(pr["jobs"].values()): busy[rid] = busy.get(rid, 0) + k
        known = {s["rid"] for s in planned}
        extra = [{"rid": r, "depth": 1, "kind": self.REC[r]["kind"], "name": self.REC[r]["name"], "runs": 0, "facs": list(self.REC[r]["facs"])}
                 for r in {**done, **busy, **left} if r not in known and r in self.REC]     # the live plan took another way
        out = []
        for s in extra + list(planned):
            d, b, l = done.get(s["rid"], 0), busy.get(s["rid"], 0), left.get(s["rid"], 0)
            out.append(dict(s, state="running" if b else "todo" if l > 0 else "done", done=d, running=b, total=d + b + l))
        return out

    # ---------- small helpers ----------
    def wait(self, s):
        if self.stop.wait(s): raise Stopped()

    def check(self):
        if self.stop.is_set(): raise Stopped()

    def say(self, *a):
        self.log(" ".join(str(x) for x in a))

    def ask(self, cmd, **args):
        """A read, asked again (3 times in all) when the game gives no answer in time: no answer must not pass for 'nothing'."""
        for n in range(3):
            self.check()
            r = self.call(cmd, **args)
            if not (isinstance(r, dict) and r.get("code") and re.search(r"timeout|timed out|deadline|may or may not", json.dumps(r).lower())): return r
            if n < 2: self.wait(2)
        return r

    # ---------- recipe index: one list_recipes per facility type ----------
    def load(self):
        mods = self.call("list_modules").get("modules")
        if mods is None: raise RuntimeError("could not read the ship's modules")
        # read into new tables and swap them in at the end: the page may ask for the list while this runs
        FAC, REC, MAKES, NAMES = {}, {}, {}, {}
        OFF = set()                   # fitted but offline (a powered-off ship has every module offline)
        for m in mods:
            if m["type_name"] in FAC_TYPES:
                NAMES[m["module_id"]] = m.get("name") or m["type_name"]
                if m["module_id"] not in self.skip:
                    # offline ones still list their recipes, so planning works; building needs them online
                    FAC.setdefault(m["type_name"], []).append(m["module_id"])
                    if not m.get("online", True):
                        OFF.add(m["module_id"])
        for ft, ids in FAC.items():
            got = self.ask("list_recipes", module_id=ids[0])
            if got.get("recipes") is None and got.get("code"):
                raise RuntimeError(f"could not read what the {ft} makes: {tidy(got.get('message') or got['code'], 120)}")
            for r in got.get("recipes") or []:
                rr = REC.setdefault(r["recipe_id"], dict(r, facs={}))
                rr["facs"][ft] = r.get("max_runs", 1)
        for rid, r in REC.items():
            for o in r["outputs_per_run"]:
                MAKES.setdefault(o["name"], []).append((rid, o["per_run"]))
        if set(NAMES) != set(self.NAMES): self._elig, self._ore = {}, {}      # other facilities: ask again which stacks qualify
        self.FAC, self.REC, self.MAKES, self.NAMES, self.OFF = FAC, REC, MAKES, NAMES, OFF
        self.rev = f"{len(REC)}:{zlib.crc32(repr(sorted((k, sorted(r['facs'])) for k, r in REC.items())).encode())}"   # changes when the list does
        if self.statbook:      # follow the same recipes the planner uses
            self.statbook.use({n: max(o, key=lambda x: x[1])[0] for n, o in
                               ((n, [x for x in v if self.REC[x[0]]["kind"] != "refine"]) for n, v in self.MAKES.items()) if o})
        return bool(self.FAC)

    def moved(self):
        """True when the ship's facilities are not the ones load() read: another ship boarded, Sections merged or detached."""
        mods = self.ask("list_modules").get("modules")
        return mods is not None and {m["module_id"] for m in mods if m["type_name"] in FAC_TYPES} != set(self.NAMES)

    def all_offline(self):
        """True when every facility the engine would use is offline (the ship is powered off)."""
        ids = [i for v in self.FAC.values() for i in v]
        return bool(ids) and all(i in self.OFF for i in ids)

    def facilities(self):
        """Every industry module on the ship, with whether the engine uses it."""
        return [{"module_id": mid, "name": n, "used": any(mid in v for v in self.FAC.values()), "parked": mid in self.skip}
                for mid, n in self.NAMES.items()]

    def targets(self):
        """What can be built here (of refining only the fuel in KG_TARGETS), for the picker."""
        out = {}
        for rid, r in self.REC.items():
            if r["kind"] == "refine" and not self.by_kg(rid): continue
            n = self.out_name(rid)
            out.setdefault(n, {"name": n, "rid": rid, "recipe": r["name"], "kind": r["kind"], "facs": list(r["facs"]),
                               "stats": self.statbook.stats(n) if self.statbook and r["kind"] != "refine" else [],
                               "per": r["outputs_per_run"][0]["per_run"], "out_unit": r["outputs_per_run"][0].get("unit") or "units",
                               "unit": "kg" if self.by_kg(rid) else "", "step": KG_TARGETS[n] if self.by_kg(rid) else 1})
        for name, what in OPEN_ALL.items():
            rs = self.open_refines(what)
            if rs: out[name] = {"name": name, "rid": what, "recipe": name, "kind": "refine", "facs": sorted({f for r in rs for f in self.REC[r]["facs"]}),
                                "stats": [], "per": 1, "out_unit": "units", "unit": "", "step": 1, "open": True}
        return sorted(out.values(), key=lambda x: x["name"].lower())

    def open_refines(self, what):
        """The refines behind an OPEN_ALL entry: ore and crude, or salvage. Not the ones that take 'any item' (fuel from fuel)."""
        return [rid for rid, r in self.REC.items() if r["kind"] == "refine" and r["inputs_per_run"][0].get("type_id")
                and (ore_tier(r["inputs_per_run"][0]["name"]) > 0) == (what == "ore")]

    def label(self, rid):
        return next((n for n, w in OPEN_ALL.items() if w == rid), None) or self.out_name(rid)

    def by_kg(self, rid):
        """Is this recipe queued by the kg? (Not C-Fuel from C-Fuel: that refine's input is 'any item'.)"""
        r = self.REC[rid]
        return self.out_name(rid) in KG_TARGETS and (r["kind"] != "refine" or bool(r["inputs_per_run"][0].get("type_id")))

    def runs_for(self, rid, qty):
        """Runs for this much of a recipe's first output (for a refine: by the ore already previewed, else an estimate)."""
        r = self.REC[rid]; o = r["outputs_per_run"][0]
        real = [c["out"][o["name"]][0] for (r2, _), c in list(self._ore.items()) if r2 == rid and c["out"] and c["out"].get(o["name"], (0,))[0] > 0]
        if real: return math.ceil(qty / max(real) - 1e-9)
        crude = r["inputs_per_run"][0]["name"] == CRUDE and r["kind"] == "refine"
        return math.ceil(qty / (o["per_run"] * (CRUDE_SHARE.get(o["name"], 1) if crude else 1)))

    def out_name(self, rid):
        return self.REC[rid]["outputs_per_run"][0]["name"]

    def find_target(self, q):
        ql = q.lower().strip()
        for rid in self.REC:
            if self.by_kg(rid) and self.out_name(rid).lower() == ql: return rid
        for rid, r in self.REC.items():          # exact recipe or output name first
            if r["kind"] != "refine" and (r["name"].lower() == ql or any(o["name"].lower() == ql for o in r["outputs_per_run"])):
                return rid
        hits = [rid for rid, r in self.REC.items() if r["kind"] != "refine" and
                ql in (r["name"] + " " + " ".join(o["name"] for o in r["outputs_per_run"])).lower()]
        if len(hits) == 1: return hits[0]
        if hits:
            raise ValueError(f"'{q}' matches {len(hits)} recipes: " + ", ".join(sorted(self.REC[h]["name"] for h in hits)[:20]))
        raise ValueError(f"no recipe on this ship makes '{q}'")

    # ---------- reads ----------
    def read_cargo(self):
        c = self.call("list_cargo")
        items = c.get("items", [])
        have, qs = {}, {}
        for i in items:
            have[i["type_name"]] = have.get(i["type_name"], 0) + i["quantity"]
            qs.setdefault(i["type_name"], []).append(i["quantity"])
        self.last_have = have          # the queue's progress bars read this (no extra calls)
        self.items = [dict(i) for i in items]      # our own copy: a started job's inputs are taken off it (book)
        # what a job can actually use: only the biggest STACK_CAP stacks of a type count, so 78 small Girder
        # stacks plan as short and more gets printed, instead of every start being refused
        have = {n: (sum(sorted(q, reverse=True)[:STACK_CAP]) if len(q) > STACK_CAP else have[n]) for n, q in qs.items()}
        # for making more of a type already at the cap, plan as if its smallest counted stack were gone: a new stack
        # only counts if it beats that one, so the shortfall has to come out as ONE stack of (short + smallest)
        self.capped = {n for n, q in qs.items() if len(q) >= STACK_CAP}
        self.cap_min = {n: sorted(qs[n], reverse=True)[STACK_CAP - 1] for n in self.capped}   # the smallest stack that counts
        self.plan_have = dict(have, **{n: sum(sorted(qs[n], reverse=True)[:STACK_CAP - 1]) for n in self.capped})
        cs = c.get("containers", [])
        self.room = (sum(x.get("free", 0) for x in cs), sum(x.get("capacity", 0) for x in cs))
        self.on_read(cargo={"free": sum(x.get("free", 0) for x in cs), "capacity": sum(x.get("capacity", 0) for x in cs)})
        return items, have

    def input_sig(self, rid, have):
        """What this recipe's inputs hold right now (a change means a refused job is worth another try)."""
        names = set()
        for inp in self.REC[rid]["inputs_per_run"]:
            if inp.get("type_id"): names.add(inp["name"])
            else: names.update(t["type_name"] for t in inp.get("qualifying_types", []))
        return tuple(sorted((n, round(have.get(n, 0), 1)) for n in names))

    @staticmethod
    def feeds(r, pend):
        """Does a running job make something this recipe takes?"""
        for inp in r["inputs_per_run"]:
            if inp.get("type_id"):
                if pend.get(inp["name"], 0) > 0: return True
            elif any(pend.get(t["type_name"], 0) > 0 for t in inp.get("qualifying_types", [])): return True
        return False

    def any_ready(self):
        """One light read: has any facility we use finished? (Picking stacks for a print can take ~30 s.)"""
        mods = self.call("list_industry").get("modules", [])
        self.on_read(jobs=mods)          # the Facilities tab shows a job right after it starts
        return any((m.get("job") or {}).get("state") == "ready" for m in mods if m["module_id"] not in self.skip and m["module_id"] not in self.far_job)

    def collect_refused(self, mod, r, items, steps, keep):
        """A finished job that would not collect. Only a hold the game calls full is worth dropping leftovers for."""
        s = json.dumps(r)
        if out_of_reach(r):
            self.far_job.add(mod); self.far.add(mod)
            self.say(f"{self.NAMES.get(mod, 'facility')}: its finished job can't be collected, the game says it is too far from your cargo. "
                     "Leaving it alone for this build (the job stays in it)")
        elif "DestinationFull" in s:
            m = re.search(r"""["']required["']\s*:\s*([\d.]+)""", s)   # m3 the game says it needs
            self.no_ahead = True      # finish the current item before making more for later ones
            mine = steps(); self.dump_leftovers(items, mine, float(m.group(1)) if m else 50, keep, self.later_steps(items), self.open_uses())
        else:
            msg = tidy(r.get("message") or r.get("code"))
            if self._collect_msg.get(mod) != msg: self.say(f"{self.NAMES.get(mod, 'facility')}: collect refused: {msg}")
            self._collect_msg[mod] = msg

    def read_jobs(self):
        mods = self.call("list_industry").get("modules", [])
        self.on_read(jobs=mods)
        J = {m["module_id"]: m.get("job") for m in mods}
        self._job.update({m: j for m, j in J.items() if j})
        return J

    def start_job(self, mod, rid, k, ids):
        """start_job, but a call that timed out ("may or may not have gone through") is checked on the facility:
        the game often starts the job and only the reply is lost."""
        res = self.call("start_job", module_id=mod, recipe_id=rid, runs=k, item_ids=ids)
        if res.get("started"): return res
        m = str(res.get("message") or res).lower()
        if "in reach" in m:     # short in the named stacks, and the game lists more of that type it can reach: add them, once
            more = [x for x in re.findall(r"\b\d{9,}\b", m.split("in reach", 1)[1]) if x not in ids]
            if more:
                self.say(f"short in the stacks named: adding {len(more)} more the game can reach")
                res = self.call("start_job", module_id=mod, recipe_id=rid, runs=k, item_ids=list(ids) + more)
                if res.get("started"): return res
                m = str(res.get("message") or res).lower()
        if "deadline" not in m and "may or may not" not in m: return res
        for _ in range(3):
            self.wait(3)
            r = self.call("list_industry")
            if r.get("code"): continue
            mods = r.get("modules", []); self.on_read(jobs=mods)
            if any(x.get("module_id") == mod and x.get("job") for x in mods):
                self.say(f"start x{k} timed out but the job is running")
                return {"started": True}
            return res
        return res

    # ---------- what a refine really gives ----------
    def ore_out(self, rid, ids):
        """{material: (amount per run, traits it lacks)} for refining these ore stacks, from the game's own preview: the
        rock decides both (Brimstone can hold no Copper; young-rift Crude Matter gives C-Salt without Entanglement).
        None when the game gives no preview. Asked once per set of stacks, again only if one of them grew."""
        key = (rid, frozenset(ids)); q = {i["item_id"]: i["quantity"] for i in self.items if i["item_id"] in key[1]}
        c = self._ore.get(key)
        if c and all(q.get(k, 0) <= v + 1e-6 for k, v in c["q"].items()) and (c["out"] is not None or time.time() - c["t"] < 300):
            return c["out"]
        mods = [m for ft in self.REC[rid]["facs"] for m in self.FAC.get(ft, [])]
        out = None
        for mod in sorted(mods, key=lambda m: (m in self.OFF, m in self.far)):
            self.check()
            pv = self.ask("preview_recipe", module_id=mod, recipe_id=rid, runs=1, item_ids=[str(i) for i in ids])
            if isinstance(pv, dict) and pv.get("outputs"):
                out = {o["type_name"]: (o.get("quantity") or 0, frozenset(c["name"] for c in o.get("changes") or []
                                        if c.get("kind") == "trait" and c.get("change") == "lost")) for o in pv["outputs"]}
                break
            if not out_of_reach(pv): break      # only "too far from this facility" is worth another one
        self._ore[key] = {"q": q, "out": out, "t": time.time()}
        return out

    def ore_batches(self, rid, lots):
        """The ore a refine can use now, split so each part's output is known: [{ids, runs, out}]. Stacks big enough for
        a run on their own are kept apart (mixing in a poor stack drags the result down), the rest go together."""
        inp = self.REC[rid]["inputs_per_run"][0]; per = inp["per_run"]
        listed = {o["name"]: (o["per_run"], frozenset()) for o in self.REC[rid]["outputs_per_run"]}
        ls = sorted((l for l in lots.get(inp["name"], []) if l["q"] > 1e-6), key=lambda l: -l["q"])
        own = [l for l in ls if l["q"] >= per - 1e-9][:self.MAX_ORE_STACKS]
        rest = [l for l in ls if l not in own]
        out = []
        for grp in [[l] for l in own] + ([rest] if rest else []):
            runs = int((sum(l["q"] for l in grp) + 1e-9) // per)
            if runs < 1: continue
            ids = [l["id"] for l in grp if l["id"] is not None]
            out.append({"lots": grp, "ids": ids, "runs": runs, "out": (self.ore_out(rid, ids) if ids else None) or listed})
        return out

    MAX_ORE_STACKS = 6     # per ore: previewed on their own, the smaller ones as one mix

    # ---------- planner ----------
    def make_lots(self, have, pending):
        """{type: [lot]}, a lot being one stack in the hold (id) or something a job will make (lost = traits it lacks)."""
        by, lots = {}, {}
        for i in self.items: by.setdefault(i["type_name"], []).append(i)
        for n, left in have.items():
            for i in sorted(by.get(n, []), key=lambda i: -i["quantity"])[:STACK_CAP]:
                q = min(i["quantity"], left)
                if q <= 1e-9: break
                lots.setdefault(n, []).append({"q": q, "id": i["item_id"], "lost": frozenset(), "new": False}); left -= q
            if left > 1e-6: lots.setdefault(n, []).append({"q": left, "id": None, "lost": frozenset(), "new": False})
        for n, left in pending.items():
            for t, q, lost in self._pend_lost + [(n, left, frozenset())]:
                q = min(q, left)
                if t == n and q > 1e-9: lots.setdefault(n, []).append({"q": q, "id": None, "lost": lost, "new": False}); left -= q
        return lots

    def plan(self, have, pending, t_rid, qty, avail=None):
        """Walk target -> inputs against cargo+pending (or an avail carried over from earlier queue items).
        Returns steps [(depth, rid, runs)], missing [(what, short, hint, ref)] and what is left over (avail, as lots).
        Every stack is followed on its own, because two stacks of one material can carry different traits."""
        REC, MAKES = self.REC, self.MAKES
        lots = self.make_lots(have, pending) if avail is None else copy.deepcopy(avail)
        steps, missing = [], []
        self.plan_used = used = {}      # what the plan takes from the hold (and pending jobs), for the Plan tab
        self.want_ore, self.want_type, self.better = {}, {}, []
        item, goals = self.out_name(t_rid), self.goal[1]
        picks = {}      # the materials chosen so far, for the stat formulas

        def draw(ls, q):
            """Take up to q out of these lots, biggest first; returns what is still short."""
            for l in sorted(ls, key=lambda l: -l["q"]):
                if q <= 1e-9: break
                t = min(l["q"], q); l["q"] -= t; q -= t
                if not l["new"] and t > 1e-6: used[l["name"]] = used.get(l["name"], 0) + t
            return max(q, 0)

        def add(name, q, lost=frozenset()):
            if q > 1e-6: lots.setdefault(name, []).append({"q": q, "id": None, "lost": lost, "new": True, "name": name})

        for n, ls in lots.items():
            for l in ls: l["name"] = n

        def need_item(name, q, d, take=True):
            short = draw(lots.get(name, []), q) if take else q
            if short <= 1e-6: return
            opts = [(rid, per) for rid, per in MAKES.get(name, []) if REC[rid]["kind"] != "refine"]
            if not opts or d > 8: missing.append((name, short, "no recipe on this ship", None)); return
            rid, per = max(opts, key=lambda x: x[1])
            runs = math.ceil(short / per); steps.append((d, rid, runs))
            add(name, runs * per - short)      # extra output beyond what we needed is available to others
            need_inputs(rid, runs, d + 1)

        def need_material(inp, q, d, rid):
            """An 'any item carrying' input takes ONE material type per job (the game refuses a mix), so pick the
            type that gets there: one already in the hold, or the one refining/printing can bring up the most.
            Only what carries the asked traits counts: stacks the recipe lists, and refines that keep them."""
            quals = [t["type_name"] for t in inp.get("qualifying_types", [])]
            if not quals: missing.append((inp["name"], q, "no material qualifies", None)); return
            traits, ids = set(inp.get("traits") or []), self.eligible_ids(rid, inp)
            fits = lambda l: l["id"] in ids if l["id"] is not None else not (l["lost"] & traits)
            good = {n: [l for l in lots.get(n, []) if fits(l)] for n in quals}
            have_t = {n: sum(l["q"] for l in good[n]) for n in quals}
            best = max(quals, key=lambda n: have_t[n])
            slot = self.statbook.slot(rid, inp.get("index"), {o["name"] for o in REC[rid]["outputs_per_run"]}) if self.statbook else None
            Q = {}      # {material: how good it makes the item}, only where the material changes a wanted stat
            if slot:
                sid = self.statbook.sid      # a material that only qualifies as a rare roll counts when you have such a stack
                Q = self.statbook.rank(item, goals, rid, slot, [n for n in quals if have_t[n] > 1e-6 or n in sid and self.statbook.usual(sid[n], slot)], picks)
            def chose(T):
                if not Q: return
                self.want_type.setdefault((rid, inp["name"]), T)
                if T in sid: picks.setdefault(f"{rid}:{slot['i']}", sid[T])
            top = max(Q.values(), default=0)
            fine = lambda n: not Q or Q.get(n, -9) >= top - 0.005      # within half a percent of the best is as good
            held = [n for n in quals if have_t[n] >= q - 1e-6 and fine(n)]
            if held: T = max(held, key=lambda n: have_t[n]); chose(T); draw(good[T], q); return
            ref, batches = {}, {}      # type -> refines listing it (best expected yield first); refine -> ore in the hold
            for r_id, r in REC.items():
                ore = r["inputs_per_run"][0]
                if r["kind"] != "refine" or not ore.get("type_id"): continue
                for o in r["outputs_per_run"]:
                    if o["name"] in quals and o["per_run"] > 0:
                        y = o["per_run"] * (CRUDE_SHARE.get(o["name"], 1) if ore["name"] == CRUDE else 1)
                        ref.setdefault(o["name"], []).append((y / ore["per_run"], r_id, ore["name"]))
                        if r_id not in batches: batches[r_id] = self.ore_batches(r_id, lots)
            for v in ref.values(): v.sort(reverse=True)
            printed = {n for n in quals if any(REC[r_id]["kind"] != "refine" for r_id, _ in MAKES.get(n, []))}
            def trial(n):     # (short left after refining, refine steps) for making the input out of type n alone
                short, st = q - have_t[n], []
                opts = [(b["out"][n][0] / REC[r_id]["inputs_per_run"][0]["per_run"], b["out"][n][0], r_id, b)
                        for _, r_id, _ in ref.get(n, []) for b in batches[r_id]
                        if b["out"].get(n, (0,))[0] > 0 and not (b["out"][n][1] & traits)]
                for _, y, r_id, b in sorted(opts, key=lambda x: -x[0]):
                    if short <= 1e-6: break
                    k = min(b["runs"], math.ceil(short / y - 1e-9))
                    if k > 0: st.append((r_id, k, b)); short -= k * y
                return max(short, 0), st
            trials = {n: trial(n) for n in quals}
            # covered by refining beats printing beats short; short: the one that takes the least ore to finish
            def cost(n):
                short = trials[n][0]
                if short <= 1e-6: return 0
                # units of ore, with pocket ores and salvage weighted as harder to find than rocks you can see
                hard = lambda ore: {2: 1, 1: 5, 0: 50}[ore_tier(ore)]
                return min((hard(ore) * short / y for y, _, ore in ref.get(n, [])), default=1e15 + short)
            level = lambda n: -round(Q.get(n, -9) / 0.005) if Q else 0      # better materials first, in half-percent steps
            order = lambda n: (trials[n][0] > 1e-6 and n not in printed, trials[n][0] > 1e-6, cost(n), -have_t[n])
            ready = [n for n in quals if trials[n][0] <= 1e-6]
            can_get = [n for n in quals if ref.get(n) or n in printed]
            star = {s: v for s, v in goals.items() if v >= 3}      # a top priority stat is a must: the best material that can be mined, carried or not
            must = [n for n in quals if n in Q and (n in ready or n in printed or any(ore_tier(ore) for _, _, ore in ref.get(n, [])))] \
                if star and Q and self.statbook.rank(item, star, rid, slot, list(Q), picks) else []
            if must: T = min(must, key=lambda n: (level(n),) + order(n))
            elif ready: T = min(ready, key=lambda n: (level(n),) + order(n))      # what you carry covers it: the best of those
            elif goals and Q and can_get: T = min(can_get, key=lambda n: (level(n),) + order(n))    # to mine anyway: what the picked stats want
            else: T = min(quals, key=order)
            chose(T)
            refs = lambda n: Ref((y, r_id, ore, n, "") for y, r_id, ore in ref.get(n, []))
            change = lambda n: self.statbook.compare(item, rid, slot, T, n, picks) if Q and n in sid and T in sid else []
            up = sorted((n for n in Q if n != T and n in can_get + ready and Q[n] > Q.get(T, -9) + 0.01), key=lambda n: (level(n),) + order(n))
            if up and T in Q:
                B = up[0]
                self.note_better(item, rid, slot, inp, T, B, q, have_t[B], [(n, trials[n][0], refs(n), change(n)) for n in up])
            short, st = trials[T]
            lacking = sum(l["q"] for l in lots.get(T, []) if not fits(l))
            dud = sum(b["runs"] for _, r_id, _ in ref.get(T, []) for b in batches[r_id] if T in b["out"] and b["out"][T][1] & traits)
            draw(good[T], min(q, have_t[T])); left = max(q - have_t[T], 0)      # only what this input needs: the rest is for the other inputs
            for r_id, k, b in st:
                draw(b["lots"], k * REC[r_id]["inputs_per_run"][0]["per_run"]); steps.append((d, r_id, k))
                w = self.want_ore.setdefault(r_id, []); w += [i for i in b["ids"] if i not in w]
                for n, (y, lost) in b["out"].items():      # everything a refine gives is there for the other inputs too
                    made = k * y
                    if n == T: t = min(left, made); left -= t; made -= t
                    add(n, made, lost)
            if short <= 1e-6: return
            if T in printed: need_item(T, short, d, take=False); return
            ores = list(dict.fromkeys(ore for _, _, ore in ref.get(T, [])[:4]))
            hint = "mine/refine: " + ", ".join(ores) if ores else "no refine gives it"
            rift = [RIFT_FOR[t] for t in inp.get("traits") or [] if t in RIFT_FOR] if CRUDE in ores else []
            if rift: hint += " (" + max(rift, key=len) + ")"
            if lacking > 0.05: hint += f"; {lacking:,.0f} kg of {T} you have lacks a needed trait"
            if dud: hint += f"; ore you carry would give {T} without it"
            full = Ref((y, r_id, ore, T, max(rift, key=len) if rift and ore == CRUDE else "") for y, r_id, ore in ref.get(T, []))
            full.others = [(n, trials[n][0], refs(n), change(n)) for n in sorted((n for n in quals if n != T and ref.get(n)), key=lambda n: (level(n),) + order(n))]
            missing.append((re.sub(r"^Any item carrying\s*[·:]\s*", "", inp["name"]) + f" (as {T}, one type per job)", short, hint,
                            full))

        def need_inputs(rid, runs, d):
            # the pickiest inputs choose first, so a looser one doesn't use up the only stack that fits them
            for inp in sorted(REC[rid]["inputs_per_run"], key=lambda i: -len(i.get("traits") or [])):
                q = inp["per_run"] * runs
                if inp.get("type_id"): need_item(inp["name"], q, d)
                else: need_material(inp, q, d, rid)

        if REC[t_rid]["kind"] == "refine":      # so many kg of a refined thing: the ore that gives the most of it first
            ore, T, short = REC[t_rid]["inputs_per_run"][0], self.out_name(t_rid), qty
            w = self.want_ore.setdefault(t_rid, [])
            for b in sorted(self.ore_batches(t_rid, lots), key=lambda b: -b["out"].get(T, (0,))[0]):
                y = b["out"].get(T, (0,))[0]
                if short <= 1e-6 or y <= 0: break
                k = min(b["runs"], math.ceil(short / y - 1e-9))
                draw(b["lots"], k * ore["per_run"]); steps.append((0, t_rid, k)); w += b["ids"]; short -= k * y
                for n, (y2, lost) in b["out"].items():      # what else comes out is there for the rest of the queue
                    if n != T: add(n, k * y2, lost)
            if short > 1e-6:
                y = REC[t_rid]["outputs_per_run"][0]["per_run"] * (CRUDE_SHARE.get(T, 1) if ore["name"] == CRUDE else 1)
                missing.append((T, short, "mine: " + ore["name"], [(y / ore["per_run"], t_rid, ore["name"], T, "")]))
            return steps, missing, lots
        runs = math.ceil(qty / REC[t_rid]["outputs_per_run"][0]["per_run"])
        steps.append((0, t_rid, runs)); need_inputs(t_rid, runs, 1)
        return steps, missing, lots

    def eligible_ids(self, rid, inp):
        """Stack ids of an 'any item carrying' input that the recipe accepts: the ones list_recipes lists for it. Read again only when a stack of one of its materials appears that it hasn't seen."""
        quals = {t["type_name"] for t in inp.get("qualifying_types", [])}
        now = {i["item_id"]: i for i in self.items if i["type_name"] in quals}
        key = (rid, inp["name"]); c = self._elig.get(key)
        if c is None or set(now) - c["seen"]:
            mod = next((self.FAC[ft][0] for ft in self.REC[rid]["facs"] if self.FAC.get(ft)), None)
            ok = set()
            if mod is not None:
                got = self.ask("list_recipes", module_id=mod, recipe_id=rid); full = got.get("recipes")
                if not full:      # no answer: go by what was known before, else by the material's name, and ask again next time
                    self.say(f"{self.REC[rid]['name']}: the game didn't say which stacks qualify, going by {'the last answer' if c else 'their type'} for now")
                    return c["ok"] if c else set(now)
                for i2 in (full[0] if full else {}).get("inputs_per_run", []):
                    if i2.get("name") == inp["name"]: ok |= {s["item_id"] for s in i2.get("stacks", [])}
            else: ok = set(now)
            c = self._elig[key] = {"seen": set(now), "ok": ok}
        return c["ok"]

    def eligible(self, rid, inp):
        """{type: amount} of what an 'any item carrying' input accepts (biggest STACK_CAP stacks per type)."""
        ok, quals = self.eligible_ids(rid, inp), {t["type_name"] for t in inp.get("qualifying_types", [])}
        qs = {}
        for i in self.items:
            if i["item_id"] in ok and i["type_name"] in quals: qs.setdefault(i["type_name"], []).append(i["quantity"])
        return {n: sum(sorted(q, reverse=True)[:STACK_CAP]) for n, q in qs.items()}

    def can_run(self, rid, have):
        """How many runs the cargo covers right now (not counting pending)."""
        n = 10 ** 9
        for inp in self.REC[rid]["inputs_per_run"]:
            if inp.get("type_id"): h = have.get(inp["name"], 0)
            else:      # one type per job, and only the stacks the recipe lists
                el = self.eligible(rid, inp)
                by = {t["type_name"]: min(have.get(t["type_name"], 0), el.get(t["type_name"], 0)) for t in inp.get("qualifying_types", [])}
                w = self.want_type.get((rid, inp["name"]))      # the plan chose a material for its stats: wait for that one
                h = by.get(w, 0) if w else max(by.values(), default=0)      # (still refining, or to be mined), never settle for another
            n = min(n, int(h // inp["per_run"]) if inp["per_run"] > 0 else n)
        return n

    def lost_of(self, rid, ids):
        """{material: traits} the output of these ore stacks lacks, from the previews already read."""
        ids, lost = {str(i) for i in ids}, {}
        for (r, key), c in self._ore.items():
            if r == rid and c["out"] and ids & {str(i) for i in key}:
                for n, (_, l) in c["out"].items(): lost[n] = lost.get(n, frozenset()) | l
        return lost

    def book(self, rid, k, have):
        """Take a started job's inputs off have and our copy of the stacks, so the next job doesn't count them again."""
        for inp in self.REC[rid]["inputs_per_run"]:
            q, ok = inp["per_run"] * k, None
            if inp.get("type_id"): t = inp["name"]
            else:      # one type per job: the one the plan chose if it covers the job, else the accepted type with the most
                el, ok = self.eligible(rid, inp), self.eligible_ids(rid, inp)
                w = self.want_type.get((rid, inp["name"]))
                t = w if el.get(w, 0) >= q - 1e-6 else max(el, key=el.get, default=None)
            if not t: continue
            have[t] = have.get(t, 0) - q
            for i in sorted((i for i in self.items if i["type_name"] == t and (ok is None or i["item_id"] in ok)), key=lambda i: -i["quantity"]):
                x = min(q, i["quantity"]); i["quantity"] -= x; q -= x
                if q <= 1e-9: break

    def pending_of(self, J):
        """What the running jobs will make; the traits a refine started here comes out without go to _pend_lost."""
        p, self._pend_lost = {}, []
        for mod, j in J.items():
            if mod in self.far_job: continue      # stuck out of reach: not on its way
            if not j: self._job_lost.pop(mod, None); continue
            if j.get("state") == "ready": continue
            rid, lost = self._job_lost.get(mod, (None, {}))
            for m in j.get("makes", []):
                n = m["type_name"]; p[n] = p.get(n, 0) + m["quantity"]
                if rid == j.get("recipe_id") and lost.get(n): self._pend_lost.append((n, m["quantity"], lost[n]))
        return p

    def note_better(self, item, rid, slot, inp, T, B, q, have, ups):
        """Remember that material B would make a better item than T, the one the plan uses for this input.
        ups = every material better than T, best first: [(material, short, Ref, stat changes against T)]."""
        old = next((b for b in self.better if b["key"] == (rid, inp["name"]) and b["use"] == T and b["better"] == B), None)
        if old:      # the same recipe planned in two places: one warning, with both amounts
            more = {n: sh for n, sh, _, _ in ups}
            old["need"] += q; old["short"] += more[B]; old["ups"] = [(n, sh + more.get(n, 0), r, st) for n, sh, r, st in old["ups"]]; return
        self.better.append({"key": (rid, inp["name"]), "part": self.REC[rid]["name"], "input": re.sub(r"^Any item carrying\s*[·:]\s*", "", inp["name"]),
                            "use": T, "better": B, "need": q, "have": have, "short": ups[0][1], "stats": ups[0][3], "ups": ups})

    def better_view(self):
        """The last plan's warnings for the page, each with the regoliths (and loot) that would fix it."""
        return [dict({k: v for k, v in b.items() if k not in ("key", "ups")}, **self.options(b["ups"], self.items)) for b in self.better]

    MIN_OPTIONS = 3      # the shopping list shows at least this many regoliths for everything, when that many exist
    MAX_LOOT = 500       # loot it would take more of than this is no real option

    def options(self, mats, items, skip=()):
        """{"options": regoliths, "loot": salvage} for getting one of these materials [(material, short, Ref, stat changes)],
        best first. The first material's regoliths come first; the next materials fill up until there are MIN_OPTIONS."""
        opts, loot, seen = [], [], set(skip)
        for n, short, ref, stats in mats:
            if short <= 1e-6: continue
            rows = {}
            for y, rid, ore, _, _ in ref:
                if ore in seen or y <= 0: continue
                per = self.REC[rid]["inputs_per_run"][0]["per_run"]; units = int(math.ceil(short / (y * per) - 1e-9) * per)
                if ore not in rows or units < rows[ore]["units"]:
                    rows[ore] = {"ore": ore, "units": units, "rocks": found_in(ore), "material": n, "short": short, "stats": stats,
                                 "note": f"{n} varies by rock, can be none" if n in VARIES.get(ore, ()) else ""}
            for r in sorted(rows.values(), key=lambda r: r["units"]):
                if ore_tier(r["ore"]) == 0:
                    if len(loot) < 3 and r["units"] <= self.MAX_LOOT: loot.append(r); seen.add(r["ore"])
                elif len(opts) + len(skip) < self.MIN_OPTIONS: opts.append(r); seen.add(r["ore"])
        for r in opts:
            v = self.unit_m3(r["ore"], items); r["m3"] = r["units"] * v if v else None
        return {"options": opts, "loot": loot}

    # ---------- shopping list ----------
    def unit_m3(self, ore, items):
        """m3 per unit of an ore: from a stack in cargo, else Show Info."""
        if ore in self._vol: return self._vol[ore]
        st = [i for i in items if i["type_name"] == ore and i["quantity"] > 0]
        if st:
            self._vol[ore] = st[0].get("volume", 0) / st[0]["quantity"]; return self._vol[ore]
        rid = next((rid for rid, r in self.REC.items() if r["kind"] == "refine" and r["inputs_per_run"][0]["name"] == ore), None)
        tid = self.REC[rid]["inputs_per_run"][0].get("type_id") if rid else None
        v = None
        if tid:
            for a in self.call("show_info", type_id=tid).get("attributes", []):
                if a.get("name") == "Volume":
                    m = re.match(r"[\d.,]+", str(a.get("raw") if a.get("raw") is not None else a.get("value") or ""))      # "1 m³"
                    v = float(m.group(0).replace(",", "")) if m else None
        self._vol[ore] = v
        return v

    def shopping(self, missing, items):
        """Ore to mine for everything still short, after what is in cargo. One unit of ore gives all its
        materials at once, so pick the fewest ores that cover every shortfall: rocks you can see first
        (pocket ores like Noble only when nothing else gives it), then the ore covering most shortfalls."""
        need, cant, per, notes, others = [], [], {}, {}, {}
        for what, short, hint, ref in missing:
            (need if ref else cant).append((what, short, {r[2]: r[0] for r in ref} if ref else {}))      # ore -> amount per UNIT of ore
            for n, sh2, r2, st in getattr(ref, "others", ()):      # other materials the same input takes, for more options
                o = others.setdefault(what, {}).setdefault(n, [0, r2, st]); o[0] += sh2
            for y, rid, ore, T, rift in ref or []:
                per[ore] = self.REC[rid]["inputs_per_run"][0]["per_run"]
                notes.setdefault((ore, what), rift if rift else f"{T} varies by rock, can be none" if T in VARIES.get(ore, ()) else "")
        def ore_units(ore, sh, y):      # whole runs only (Crude Matter goes in 30 at a time)
            return int(math.ceil(sh / (y * per[ore]) - 1e-9) * per[ore])
        picks = []
        while need:
            cands = {ore for _, _, ys in need for ore in ys}

            def score(ore):
                cov = [(w, sh, ys) for w, sh, ys in need if ore in ys]
                units = max(ore_units(ore, sh, ys[ore]) for w, sh, ys in cov)
                return (ore_tier(ore), len(cov), -units), cov, units
            ore = max(sorted(cands), key=lambda o: score(o)[0]); _, cov, units = score(ore)
            alt = {}      # what else would do: {ore: (units, what it covers)}
            for w, sh, ys in cov:
                for o2, y in ys.items():
                    if o2 != ore: u, ws = alt.get(o2, (0, [])); alt[o2] = (max(u, ore_units(o2, sh, y)), ws + [w])
            rows = [{"ore": o2, "units": u, "rocks": found_in(o2), "material": "", "stats": [], "only": ws if len(ws) < len(cov) else [],
                     "note": "; ".join(dict.fromkeys(notes[(o2, w)] for w in ws if notes.get((o2, w))))}
                    for o2, (u, ws) in sorted(alt.items(), key=lambda kv: (-len(kv[1][1]), kv[1][0]))]
            loot = [r for r in rows if ore_tier(r["ore"]) == 0 and r["units"] <= self.MAX_LOOT][:3]
            alts = [r for r in rows if ore_tier(r["ore"]) > 0][:max(self.MIN_OPTIONS - 1, 0)]
            for r in alts:
                v = self.unit_m3(r["ore"], items); r["m3"] = r["units"] * v if v else None
            if len(cov) == 1 and len(alts) < self.MIN_OPTIONS - 1:      # few regoliths give this material: other materials the input takes
                w = cov[0][0]
                alts += self.options([(n, sh2, r2, st) for n, (sh2, r2, st) in others.get(w, {}).items()], items,
                                     skip=[ore] + [r["ore"] for r in alts])["options"]
            v = self.unit_m3(ore, items)
            picks.append({"ore": ore, "units": units, "m3": units * v if v else None,
                          "rocks": found_in(ore),
                          "note": "; ".join(dict.fromkeys(notes[(ore, w)] for w, _, _ in cov if notes.get((ore, w)))),
                          "covers": [{"what": w, "short": sh} for w, sh, ys in cov],
                          "alts": alts, "loot": loot})
            need = [n for n in need if ore not in n[2]]
        return {"ores": picks, "cant": [{"what": w, "short": sh} for w, sh, _ in cant]}

    # ---------- plan a whole queue against one cargo ----------
    def plan_queue(self, queue, goals=None, opens=()):
        """queue = [(rid, qty)]. Earlier items use things up first; the shopping list covers what is left short.
        goals = one {stat: weight} per item: the stats picked for it."""
        items, have = self.read_cargo(); J = self.read_jobs()
        avail, all_missing, out = None, [], []
        for n, (rid, qty) in enumerate(queue):
            if n in opens:      # open-ended: made from whatever is left, so there is nothing to plan or shop for
                out.append({"rid": rid, "qty": 0, "per": 1, "unit": "", "name": self.label(rid), "recipe": self.label(rid), "open": True,
                            "steps": [], "missing": [], "goals": {}, "better": [], "judged": False, "have": []}); continue
            self.goal = (self.out_name(rid), goals[n] if goals else {})
            steps, missing, avail = self.plan(have, self.pending_of(J), rid, qty, avail)
            out.append({"rid": rid, "qty": qty, "per": self.REC[rid]["outputs_per_run"][0]["per_run"], "unit": "kg" if self.by_kg(rid) else "", "name": self.out_name(rid), "recipe": self.REC[rid]["name"],
                        "steps": [{"rid": r, "depth": d, "kind": self.REC[r]["kind"], "name": self.REC[r]["name"], "runs": n,
                                   "facs": list(self.REC[r]["facs"])} for d, r, n in self.merge_steps(steps)],
                        "missing": [{"what": w, "short": sh, "hint": h} for w, sh, h, _ in missing],
                        "goals": dict(self.goal[1]), "better": self.better_view(), "judged": bool(self.want_type),
                        "have": [{"name": n, "use": u, "hold": self.last_have.get(n, 0)}
                                 for n, u in sorted(self.plan_used.items(), key=lambda kv: kv[0].lower())]})
            all_missing += missing
        return {"items": out, "shopping": self.shopping(all_missing, items), "t": time.time()}

    def max_kg(self, rid, before=()):
        """(kg, more, steps): the most of a by-the-kg target the ready ingredients in the hold make, after what earlier queue
        items [(rid, qty)] take; more = with other things refined or printed for it first (steps), 0 when that adds nothing."""
        self.goal = (self.out_name(rid), {})
        items, have = self.read_cargo(); lots = self.make_lots(have, self.pending_of(self.read_jobs()))
        for r, qty in before: lots = self.plan(have, {}, r, qty, lots)[2]
        T = self.out_name(rid)
        if self.REC[rid]["kind"] == "refine":
            return math.floor(sum(b["runs"] * b["out"].get(T, (0,))[0] for b in self.ore_batches(rid, lots))), 0, []
        per = self.REC[rid]["outputs_per_run"][0]["per_run"]      # printed: the most runs the plan can cover with nothing short
        def most(ready):      # ready: from ingredients already made, refining and printing nothing else first
            def fits(n):
                self.check(); steps, missing, _ = self.plan(have, {}, rid, n * per, lots)
                return not missing and not (ready and any(s[1] != rid for s in steps))
            lo, hi = 0, 1
            while hi * per < 9_999_999 and fits(hi): lo, hi = hi, hi * 2
            while hi - lo > 1:
                mid = (lo + hi) // 2
                lo, hi = (mid, hi) if fits(mid) else (lo, mid)
            return lo
        now, top = most(True), most(False)
        if top <= now: return math.floor(now * per), 0, []
        return math.floor(now * per), math.floor(top * per), [s for s in self.merge_steps(self.plan(have, {}, rid, top * per, lots)[0]) if s[1] != rid]

    # ---------- building ----------
    MAX_PREVIEWS = 10      # per input: each is one light read, only when a job starts

    def preview_stats(self, mod, rid, runs, ids):
        """{(output, stat): (amount, better)} for these stacks, or None if they don't cover the job."""
        pv = self.call("preview_recipe", module_id=mod, recipe_id=rid, runs=runs, item_ids=ids)
        if not isinstance(pv, dict) or pv.get("code") or not pv.get("outputs"): return None
        out = {}
        for o in pv["outputs"]:
            for c in o.get("changes", []):
                m = re.search(r"[-+]?\d[\d,]*\.?\d*(?:[eE][-+]?\d+)?", str(c.get("amount", "")))
                if m: out[(o.get("type_name"), c.get("name"))] = (float(m.group(0).replace(",", "")), c.get("better"))
        return out

    def judge(self, rid, cands):
        """How good the finished item gets with each candidate's preview, as {id(stats): score}; None when that can't be told.
        The game marks a finished module's stats better or worse, but not a part's numbers, so those go through the formulas."""
        item, goals = self.goal
        if not item: return None
        if rid is not None and self.out_name(rid) == item:      # the item itself: only the picked stats count, if the game lists any of them
            got = {k[1] for _, _, st in cands for k in st if k[0] == item}
            w = {n: v for n, v in goals.items() if n in got}
            if w: return {id(st): sum(v * st.get((item, n), (0,))[0] / (max(abs(c[2].get((item, n), (0,))[0]) for c in cands) or 1)
                                      * (-1 if self.lower_is_better(item, n) else 1) for n, v in w.items()) for _, _, st in cands}
        if not self.statbook: return None
        part = self.out_name(rid)
        sc = {id(st): self.statbook.score_part(item, goals, part, {n: a for (o, n), (a, _) in st.items() if o == part}) for _, _, st in cands}
        return sc if max(sc.values()) - min(sc.values()) > 1e-9 else None

    def lower_is_better(self, item, stat):
        return any(s["name"] == stat and s["lower"] for s in self.statbook.stats(item)) if self.statbook else False

    @staticmethod
    def rank(cands, judged=None):
        """cands = [(label, ids, stats)]. Each stat is scaled 0..1 across the candidates, the right way round
        (the game marks a change better or worse), and summed; the best total wins."""
        if judged: return max(cands, key=lambda c: judged[id(c[2])]), lambda st: judged[id(st)]
        keys = {k for _, _, st in cands for k in st}
        dirs = {}
        for k in keys:
            for _, _, st in cands:
                if k in st and st[k][0] != 0 and st[k][1] is not None:
                    dirs[k] = 1 if (st[k][0] > 0) == bool(st[k][1]) else -1; break
        def score(st):
            t = 0.0
            for k, d in dirs.items():
                vals = [c[2].get(k, (0, None))[0] for c in cands]
                lo, hi = min(vals), max(vals)
                if hi > lo:
                    n = (st.get(k, (0, None))[0] - lo) / (hi - lo)
                    t += n if d > 0 else 1 - n
            return t
        return max(cands, key=lambda c: score(c[2])), score

    def fills_right(self, mod, rid, runs, ids, auto, kinds):
        """Would the game fill the inputs left unnamed with the material the plan chose? auto = {input name: material}."""
        got = self.ask("preview_recipe", module_id=mod, recipe_id=rid, runs=runs, item_ids=ids)
        ins = {x.get("name"): x for x in got.get("inputs") or []}
        return not got.get("code") and all(ins.get(n, {}).get("draws") and all(kinds.get(str(d["item_id"])) == w for d in ins[n]["draws"]) for n, w in auto.items())

    def pick_best(self, mod, rid, runs, leave=True):
        """Choose the stacks for every input so what comes out has the best stats, using the server's own preview.
        The game blends every stack it is given in proportion to size, so for each input it compares each stack
        that can cover the job alone, and when none can, the best ones topped up with the biggest; specific parts
        (a Thruster Chamber stack rolls its own stats too) as well as 'any item carrying' materials."""
        full = self.call("list_recipes", module_id=mod, recipe_id=rid).get("recipes", [{}])[0]; pick = []
        type_of = {str(x["item_id"]): x.get("type_name") for inp in full.get("inputs_per_run", []) for x in inp.get("stacks", [])}
        if self.only is not None:
            for inp in full.get("inputs_per_run", []):
                inp["stacks"] = [dict(x, quantity=min(x["quantity"], self.only[x["item_id"]])) for x in inp.get("stacks", []) if self.only.get(x["item_id"], 0) > 1e-6]
        if full.get("kind") == "refine":   # ore: just feed the biggest stacks
            want = self.want_ore.get(rid) or []      # the stacks the plan chose: others may give it without a needed trait
            for inp in full.get("inputs_per_run", []):
                by, got = {s["item_id"]: s for s in inp.get("stacks", [])}, 0
                for i in want:
                    if i in by and got < inp["per_run"] * runs - 1e-9: pick.append(str(i)); got += by[i]["quantity"]
                if not want:      # the biggest until they cover it: freshly mined ore comes in many small stacks
                    for s in sorted(by.values(), key=lambda s: -s["quantity"])[:STACK_CAP]:
                        if got >= inp["per_run"] * runs - 1e-9: break
                        pick.append(str(s["item_id"])); got += s["quantity"]
            return pick
        for inp in full.get("inputs_per_run", []):    # an input the stacks can't cover: every preview would fail, skip them
            if sum(s["quantity"] for s in inp.get("stacks", [])) < inp["per_run"] * runs - 1e-9: return pick
        def cover(inp):
            """The biggest stacks until they cover the job: the fallback pick, and what the inputs not chosen yet
            stand in with during previews (left out, the game draws one stack of its own and the preview fails).
            An input draws from ONE type of material, so the stacks all come from the type that covers best."""
            by = {}
            for s in inp.get("stacks", []): by.setdefault(s.get("type_name"), []).append(s)
            best = []
            for sts in by.values():
                sts = sorted(sts, key=lambda s: -s["quantity"])[:STACK_CAP]
                grp, have = [], 0
                for s in sts:
                    if have >= inp["per_run"] * runs - 1e-9: break
                    grp.append(s); have += s["quantity"]
                key = (have >= inp["per_run"] * runs - 1e-9, -len(grp) if have >= inp["per_run"] * runs - 1e-9 else have)
                if not best or key > best[0]: best = [key, grp]
            return [str(s["item_id"]) for s in (best[1] if best else [])]
        # the game sends a named stack to the FIRST input that takes its material (Nest: two C-Salt inputs, and the big
        # C-Salt only fits the second, so naming it is a SlotMismatch). A material an earlier input takes is never
        # named for a later one: the game fills that input by itself from what is left. When that is the very material the plan
        # chose (Girder: Nickel-iron for both metals), naming another one would spoil the pick, so the input is left to the game.
        inps, claimed, auto = [], set(), {}
        for inp in full.get("inputs_per_run", []):
            kinds = {inp["name"]} if inp.get("type_id") else {t["type_name"] for t in inp.get("qualifying_types", [])}
            w = self.want_type.get((rid, inp["name"]))
            if leave and w in claimed and not inp.get("type_id"): auto[inp["name"]] = w
            inps.append(dict(inp, stacks=[] if inp["name"] in auto else [x for x in inp.get("stacks", []) if x.get("type_name") not in claimed]))
            claimed |= kinds
        for x in inps:      # the material the plan chose for this input, when it covers the job
            w = self.want_type.get((rid, x["name"]))
            mine = [i for i in x["stacks"] if i.get("type_name") == w]
            if w and sum(sorted((i["quantity"] for i in mine), reverse=True)[:STACK_CAP]) >= x["per_run"] * runs - 1e-9: x["stacks"] = mine
        inps = [x for x in inps if x["stacks"]]
        for i, inp in enumerate(inps):
            stacks = sorted(inp.get("stacks", []), key=lambda s: -s["quantity"])
            base = cover(inp)
            if len(stacks) < 2: pick += base; continue
            rest = [x for later in inps[i + 1:] for x in cover(later)]
            need = inp["per_run"] * runs
            name = re.sub(r"^Any item carrying\s*[·:]\s*", "", inp["name"])
            alone = [s for s in stacks if s["quantity"] >= need - 1e-9]
            sets = [[s] for s in alone[:self.MAX_PREVIEWS]]
            if len(sets) < self.MAX_PREVIEWS:   # stacks too small alone: each one topped up with the biggest others
                for s in [x for x in stacks if x not in alone][:self.MAX_PREVIEWS - len(sets)]:
                    grp, have = [s], s["quantity"]
                    for f in stacks:
                        if have >= need - 1e-9 or len(grp) >= STACK_CAP: break
                        if f is not s and f.get("type_name") == s.get("type_name"): grp.append(f); have += f["quantity"]   # one type per input
                    if have >= need - 1e-9: sets.append(grp)
            cands = []
            for grp in sets:
                self.check()
                key = (rid, inp["name"], grp[0]["item_id"], *auto) if len(grp) == 1 else None
                if key in self._seen: st = self._seen[key]      # checked before: no new preview
                else:
                    st = self.preview_stats(mod, rid, runs, pick + [str(x["item_id"]) for x in grp] + rest)
                    if key and st is not None: self._seen[key] = st
                if st is not None: cands.append((grp, [str(x["item_id"]) for x in grp], st))
            if not cands: pick += base; continue      # no preview worked: still name stacks that cover the job
            if len(cands) == 1 or all(c[2] == cands[0][2] for c in cands):
                pick += cands[0][1]; continue      # all the same: take the first (biggest) and move on
            (grp, ids, st), score = self.rank(cands, self.judge(rid, cands))
            worst = min(cands, key=lambda c: score(c[2]))
            num = lambda v: f"{v:+,.0f}" if abs(v) >= 100 else f"{v:+.4g}"
            diff = "; ".join(f"{k[1]} {num(st.get(k, (0,))[0])} vs {num(worst[2].get(k, (0,))[0])}"
                             for k in sorted(set(st) | set(worst[2])) if st.get(k, (0,))[0] != worst[2].get(k, (0,))[0])[:200]
            what = " + ".join(f"{x['quantity']:,.4g} {x['type_name']}" for x in grp[:3]) + (" …" if len(grp) > 3 else "")
            self.say(f"   best {name}: {what} (of {len(cands)} tried{': ' + diff if diff else ''})")
            pick += ids
        pick = list(dict.fromkeys(pick))
        if auto and not self.fills_right(mod, rid, runs, pick, auto, type_of): return self.pick_best(mod, rid, runs, False)      # it would not: name what can be named
        for n, w in auto.items(): self.say(f"   {re.sub(r'^Any item carrying.*?[·:] *', '', n)}: {w} too (the game fills it in)")
        return pick

    def dump_leftovers(self, items, steps, force_m3, keep, later=(), spare=()):
        if keep: self.say("hold full and Keep leftovers is on: waiting for room"); return
        needed, keep_ids = set(spare), set()
        for _, rid, runs in list(steps) + list(later):
            for inp in self.REC[rid]["inputs_per_run"]:
                if inp.get("type_id"): needed.add(inp["name"]); continue
                # "any item carrying ..." (e.g. a section's any solid ore): keep only enough stacks to cover it,
                # non-leftover types first, so the rest of the Olivine/Pyroxene can still go (was: kept every stack)
                quals = {t["type_name"] for t in inp.get("qualifying_types", [])}
                q = inp["per_run"] * max(1, runs)
                ok = self.eligible_ids(rid, inp)      # stacks without the trait don't help, so they are no reason to keep them
                for i in sorted((i for i in items if i["type_name"] in quals and i["item_id"] in ok), key=lambda i: (i["type_name"] in JUNK, -i["quantity"])):
                    if q <= 0: break
                    keep_ids.add(i["item_id"]); q -= i["quantity"]
        junk = [i for i in items if i["type_name"] in JUNK and i["type_name"] not in needed and i["item_id"] not in keep_ids]
        vol = sum(i.get("volume", 0) for i in junk)
        if (later or spare) and (not junk or vol < force_m3): return self.dump_leftovers(items, steps, force_m3, keep)      # not enough: only the current item's are safe
        if not junk or vol < force_m3: self.say(f"hold full: only {vol:.0f} m3 of leftovers to drop, need {force_m3:.0f}"); return
        r = self.call("jettison", item_ids=[str(i["item_id"]) for i in junk])
        self.say(f"hold full: jettisoned {len(junk)} leftover stacks ({vol:.0f} m3) into one can" if not r.get("code")
                 else "jettison refused: " + tidy(r.get("message")))

    def start_steps(self, steps, have, idle, need, prog, pend, t_rid, early=False, hold=()):
        """Start every planned step the hold covers on the idle facilities, deepest first. Returns (jobs started, whether a job
        finished meanwhile: collect it before starting more). early = for a later queue item; hold = recipes not to start."""
        started, again, kg = 0, False, self.by_kg(t_rid)
        for d, rid, runs in sorted(steps, key=lambda s: -s[0]):
            if again: break
            self.check()
            r = self.REC[rid]
            n = min(runs, self.can_run(rid, have))
            if n <= 0 or rid in hold: continue
            sig = self.input_sig(rid, have)
            if self._nocover.get((rid, early)) == sig: continue    # refused for this exact cargo already: wait for a change
            one = r["kind"] != "refine" and self.out_name(rid) in self.capped and rid != t_rid      # the item itself is counted by its jobs, in any stack
            if one and early: continue
            if one:     # past the stack cap: the whole shortfall in ONE job on one facility, or a stack the game ignores
                if n < runs or runs > max(r["facs"].values()):
                    msg = (f"{self.out_name(rid)} is in {STACK_CAP}+ stacks: waiting to make {runs} runs as one stack"
                           + ("" if runs <= max(r["facs"].values()) else f" (more than one job allows: {max(r['facs'].values())})"))
                    if getattr(self, "_onemsg", None) != msg: self.say(msg); self._onemsg = msg
                    continue
            elif r["kind"] != "refine" and n < min(BATCH, runs, max(r["facs"].values())) and self.feeds(r, pend):
                continue   # more of its input is being refined: wait for a bigger job instead of a run or two
            # spread the runs over EVERY idle facility that can make it (was: one facility per step per round)
            free = [(ft, m, mx) for ft, mx in r["facs"].items() for m in self.FAC.get(ft, []) if m in idle]
            if any(m not in self.far and m not in self.OFF for ft in r["facs"] for m in self.FAC.get(ft, [])):
                free = [f for f in free if f[1] not in self.far]      # wait for one in reach, even while it is busy
            while n > 0 and free:
                self.check()
                ft, mod, mx = free.pop(0)
                if one and mx < n: continue                                   # this facility can't take it in one job
                k = n if one else max(1, min(mx, n, -(-n // (len(free) + 1))))   # an even share, capped by the facility's max runs
                ids = self.pick_best(mod, rid, k)
                res = self.start_job(mod, rid, k, ids)
                cap = re.search(r"at most (\d+)", str(res.get("message") or res)) if not res.get("started") else None
                if cap and 0 < int(cap.group(1)) < k:      # the game says how many these stacks allow: start that many now
                    self.say(f"{r['name']} x{k} too many for these stacks: starting x{cap.group(1)}")
                    k = int(cap.group(1))
                    res = self.start_job(mod, rid, k, ids)
                if res.get("started"):
                    self.say(f"started {r['name']} x{k} on {ft}" + (f" (open-ended: {self.goal[0]})" if early == "open" else f" (ahead, for {self.goal[0]})" if early else "")); idle.discard(mod); started += 1
                    prog["jobs"][mod] = (rid, k); self._job.pop(mod, None); self._began[mod] = time.time(); need[rid] = max(0, need.get(rid, 0) - k)
                    if r["kind"] == "refine": self._job_lost[mod] = (rid, self.lost_of(rid, ids))
                    self.book(rid, k, have)
                    n = min(n - k, self.can_run(rid, have))
                    ready = self.any_ready()                         # also refreshes the Facilities tab after EVERY start
                    if r["kind"] != "refine" and ready:              # a job finished while this one was being set up:
                        again = True; break                          # collect it and refill now, not after every start
                else:
                    m = str(res.get('message') or res)
                    if "not even one run" in m:
                        if self._nocover.get((rid, early)) != sig: self.say(f"{r['name']}: what's here can't cover a run yet: {tidy(m)}")
                        self._nocover[rid, early] = sig
                    elif out_of_reach(res):      # the stacks are out of this facility's reach: try the next
                        if mod not in self.far: self.say(f"{self.NAMES.get(mod, ft)}: out of reach of your cargo, leaving it out")
                        self.far.add(mod)
                        if free: continue
                        if all(m2 in self.far or m2 in self.OFF for f2 in r["facs"] for m2 in self.FAC.get(f2, [])):
                            self.say(f"{r['name']} refused: every facility that makes it is out of reach of your cargo")
                            self._nocover[rid, early] = sig      # try again only when the hold changes
                    else: self.say(f"{r['name']} x{k} refused: {tidy(m)}")
                    break
        return started, again

    # ---------- working ahead: idle facilities start on the next queue items ----------
    def uses(self, rid):
        """Every material and part that could go into a recipe, all the way down."""
        out, todo = set(), [rid]; seen = set()
        while todo:
            r = todo.pop()
            if r in seen: continue
            seen.add(r)
            for inp in self.REC[r]["inputs_per_run"]:
                for n in ([inp["name"]] if inp.get("type_id") else [t["type_name"] for t in inp.get("qualifying_types", [])]):
                    if n not in out: out.add(n); todo += [x for x, _ in self.MAKES.get(n, [])]
        return out

    def later_items(self, have, pend, lots, J):
        """The items after the current one, in order: (n, rid, prog, steps, lots before it, may its product be made now).
        lots = what earlier items leave. Stops at an item that would mix with an unfinished one: its own product or an
        ingredient is what that one is making, so counting them apart would go wrong."""
        before = [self.queue[self.at][0]]; self.rest = None
        for n in range(self.at + 1, len(self.queue)):
            if n in self.open: continue
            rid, qty = self.queue[n]; T, needs = self.out_name(rid), self.uses(rid)
            if any(self.out_name(b) == T or self.out_name(b) in needs for b in before): return
            prog = self.progs.setdefault(n, self.new_prog())
            left = qty - self.counted(n)
            self.goal = (T, self.goals[n] if self.goals else {})
            steps, after = [], lots
            if left > (0.5 if self.by_kg(rid) else 1e-6): steps, _, after = self.plan(have, pend, rid, left, lots)
            yield n, rid, prog, steps, lots, not any(T in self.uses(b) for b in before)
            before.append(rid); lots = after
        self.rest = lots      # what every counted item leaves, for the open-ended ones

    def later_steps(self, items):
        """The steps later queue items still need, for what not to throw away."""
        if self.at + 1 >= len(self.queue): return []
        goal = self.goal
        try: return [x for _, _, _, st, _, _ in self.later_items(self.plan_have, {}, self.make_lots(self.plan_have, {}), {}) for x in st]
        finally: self.goal = goal

    def ahead(self, idle, need, short):
        """Start jobs for later queue items on facilities the current item has no use for now. It only gets what the current
        item leaves over; while that one still has steps to start, one facility that can run them stays free for it."""
        idle = set(idle)
        if not short:
            for rid in [r for r, n in need.items() if n > 0]:
                can = [m for ft in self.REC[rid]["facs"] for m in self.FAC.get(ft, []) if m in idle and m not in self.far]
                if can: idle.discard(can[0])
        if self.at + 1 >= len(self.queue) and not self.open or not idle: return 0, False
        if self.room[1] and self.room[0] < min(50, 0.1 * self.room[1]): return 0, False      # keep room for what is being made
        mine, total = self.goal, 0
        J = self.read_jobs()
        if any(j and j.get("state") == "ready" for m, j in J.items() if m not in self.skip and m not in self.far_job): return 0, True      # collect it first, or it gets made twice
        _, have = self.read_cargo(); pend = self.pending_of(J)
        t_rid, qty = self.queue[self.at]; left = qty - self.counted(self.at)
        lots = self.plan(have, pend, t_rid, left)[2] if left > 1e-6 else self.make_lots(have, pend)
        stacks = self.items
        try:
            for n, rid, prog, steps, free, final in self.later_items(have, pend, lots, J):
                todo = {}
                for _, r, k in steps: todo[r] = todo.get(r, 0) + k
                prog.update(left=todo)
                mine_have = self.only_lots(free, stacks)
                k, again = self.start_steps(steps, mine_have, idle, todo, prog, pend, rid, True, () if final else (rid,))
                self.only, self.items = None, stacks; total += k
                if again or not idle: return total, again
            if self.open and self.rest is not None:
                k, again = self.open_start(idle, self.only_lots(self.rest, stacks), pend, self.rest,
                                           [r for n, (r, _) in enumerate(self.queue) if n >= self.at and n not in self.open])
                return total + k, again or k > 0      # what it took is off the leftovers only after a fresh look
            return total, False
        finally: self.only, self.items, self.goal = None, stacks, mine

    def only_lots(self, lots, stacks):
        """Limit what jobs may use to these lots. Returns it as {type: amount}."""
        q, have = {}, {}
        for ls in lots.values():
            for l in ls:
                if l["id"] is not None and l["q"] > 1e-6: q[l["id"]] = q.get(l["id"], 0) + l["q"]
        self.only, self.items = q, [dict(i, quantity=q[i["item_id"]]) for i in stacks if i["item_id"] in q]
        for i in self.items: have[i["type_name"]] = have.get(i["type_name"], 0) + i["quantity"]
        return have

    # ---------- open-ended items: made from what is left over, until the time is up ----------
    def open_uses(self):
        """What the open-ended items are made from: the last leftovers to throw away."""
        return {n for i in self.open if self.queue[i][0] in self.REC for n in self.uses(self.queue[i][0])}

    def open_steps(self, rid, have, pend, lots):
        """(steps, missing for one run) for as much of an open-ended item as can be made now."""
        if rid not in self.REC or self.REC[rid]["kind"] == "refine":
            rs = [rid] if rid in self.REC else self.open_refines(rid)
            can = {}
            for r in rs:
                self.want_ore.pop(r, None)      # any stack will do, whatever an earlier plan chose
                inp = self.REC[r]["inputs_per_run"][0]      # one job takes no more than STACK_CAP stacks
                top = sorted((i["quantity"] for i in self.items if i["type_name"] == inp["name"]), reverse=True)[:STACK_CAP]
                can[r] = min(self.can_run(r, have), int((sum(top) + 1e-9) // inp["per_run"]))
            self._grow.update({r: (0, 0, 0) for r, k in can.items() if k <= 0})
            out = [(0, r, k) for r, k in can.items() if k > 0]
            return [s for s in sorted(out, key=lambda s: -s[2]) if self.settled_in(s[1], s[2], max(self.REC[s[1]]["facs"].values()))], []
        facs = self.REC[rid]["facs"]; per = self.REC[rid]["outputs_per_run"][0]["per_run"]
        top = sum(mx * len(self.FAC.get(ft, [])) for ft, mx in facs.items())      # enough to fill every facility that makes it
        steps, missing, _ = self.plan(have, pend, rid, per, lots)
        if missing: self._grow[rid] = (0, 0, 0); return [], missing
        lo, hi = 1, top + 1
        while hi - lo > 1:
            self.check(); mid = top if hi > top else (lo + hi) // 2
            if self.plan(have, pend, rid, mid * per, lots)[1]: hi = mid
            else: lo = mid
        if not self.settled_in(rid, lo, max(facs.values())): return [], []
        return self.plan(have, pend, rid, lo * per, lots)[0], []      # last, so the materials chosen are this plan's

    def settled_in(self, rid, runs, full):
        """Start now, or wait for a bigger job because more is still coming in (mining)?"""
        now = time.time(); had = self._grow.get(rid)
        if had is None: self._grow[rid] = (runs, 0, 0); return True      # first look: what is in the hold already
        if runs > had[0]: self._grow[rid] = had = (runs, now, had[2] or now)
        else: self._grow[rid] = had = (runs, had[1], had[2])
        return runs >= full or now - had[1] >= SETTLE_S or now - had[2] >= GROW_S

    def open_start(self, idle, have, pend, lots, counted=()):
        """Start jobs for one open-ended item: the one with the fewest running, on no more than its share of the free
        facilities. have/lots = what it may use; counted = the queue items still being counted, whose parts it leaves alone.
        Returns (jobs started, whether to look again at once)."""
        order = sorted(self.open, key=lambda n: (len((self.progs.get(n) or self.new_prog())["jobs"]), sum((self.progs.get(n) or self.new_prog())["done"].values()), n))
        for i, n in enumerate(order):
            rid = self.queue[n][0]; prog = self.progs.setdefault(n, self.new_prog())
            if rid in self.REC and any(self.out_name(rid) == self.out_name(b) or self.out_name(rid) in self.uses(b) for b in counted): continue
            self.goal = (self.label(rid), self.goals[n] if self.goals else {})
            steps, missing = self.open_steps(rid, have, pend, lots)
            todo = {}
            for _, r, k in steps: todo[r] = todo.get(r, 0) + k
            prog.update(left=todo, missing=[{"what": w, "short": sh, "hint": h} for w, sh, h, _ in missing])
            if not steps: continue
            mine = set()
            for ids in self.FAC.values():
                free = [m for m in ids if m in idle and m not in self.far]; mine.update(free[:-(-len(free) // (len(order) - i))])
            if not mine: continue
            k, again = self.start_steps(steps, dict(have), mine, todo, prog, pend, rid if rid in self.REC else steps[0][1], "open")
            if k:
                for r in {rid, *(j[0] for j in prog["jobs"].values())} & set(self._grow): self._grow[r] = (self._grow[r][0], 0, 0)      # what is left over is not 'still coming in'
                return k, True
            if again: return 0, True
        return 0, False

    def run_open(self, end, keep):
        """After the counted items: keep making the open-ended ones from everything in the hold until the time is up."""
        self.at, self.prog = len(self.queue), self.new_prog(); self.no_ahead = False
        self.say("===== open-ended, until the time is up or Stop: " + ", ".join(self.label(self.queue[n][0]) for n in self.open) + " =====")
        items, _ = self.read_cargo()
        while True:
            self.check()
            J = self.gather(items, lambda: [], keep)
            items, have = self.read_cargo()
            if time.time() > end:
                n = sum(1 for m, j in J.items() if j and m not in self.skip and m not in self.far_job)
                self.say("time up: no new open-ended jobs" + (f" ({n} still in the facilities, the next build collects them)" if n else ""))
                self.waiting = None; return
            pend = self.pending_of(J)
            k, again = self.open_start(self.idle_of(J), have, pend, self.make_lots(have, pend))
            if k: self.waiting = None; continue
            busy = [j.get("seconds_left") or ROUND_S for m, j in J.items() if j and j.get("state") != "ready" and m not in self.skip]
            if busy or again: self.waiting = None
            else:
                if not self.waiting: self.say("nothing to work on right now: carries on when more comes into the hold")
                self.waiting = "waiting for more to come in"
            self.wait(max(5, min(ROUND_S, (min(busy) + 2) if busy else ROUND_S)))

    def idle_of(self, J):
        """Facilities free for a new job: never an offline one, nor one whose new job the game doesn't show yet."""
        taken = {m for p in self.progs.values() for m in p["jobs"]}
        return {mod for ids in self.FAC.values() for mod in ids if not J.get(mod) and mod not in self.OFF and mod not in taken}

    def gather(self, items, steps, keep):
        """Read the facilities, settle the books and collect what is finished. steps() = what not to throw away when the hold
        is full. Returns the jobs."""
        J = self.read_jobs(); self.adopt(J)
        for p in list(self.progs.values()) if J else []:      # a facility that left the ship took its job along
            for m in [m for m in p["jobs"] if m not in J]: p["jobs"].pop(m)
        seen = lambda m: m in self._job or time.time() - self._began.get(m, 0) > 60      # a new job can take a moment to show up
        for mod in {m for p in self.progs.values() for m in p["jobs"] if m in J and not J[m] and seen(m)}: self.step_ended(mod)   # collected by hand in the game
        collected = False
        for mod, j in J.items():
            if mod in self.skip or mod in self.far_job or not j or j.get("state") != "ready": continue
            r = self.call("collect_output", module_id=mod)
            if r.get("code"): self.collect_refused(mod, r, items, steps, keep)
            else:
                collected = True; self.step_ended(mod, j)
                self.say("collected", ", ".join(f"{m['quantity']:.0f} {m['type_name']}" for m in j.get("makes", [])[:3]))
        return self.read_jobs() if collected else J

    def build(self, t_rid, qty, minutes=240, keep=False):
        """Build qty of the target. True when done, False when stuck or out of time (Stopped when told to stop)."""
        T_OUT = self.out_name(t_rid)
        items, have = self.read_cargo()
        kg = self.by_kg(t_rid)
        if kg: self.say(f"target: {qty:,.0f} kg {T_OUT}")
        else: self.say(f"target: {qty} x {T_OUT} (recipe {t_rid} '{self.REC[t_rid]['name']}')")
        end = time.time() + minutes * 60
        while True:
            self.check()
            J = self.gather(items, lambda: self.plan(have, {}, t_rid, qty)[0], keep)
            items, have = self.read_cargo(); done = self.counted(self.at, False)
            if done >= qty - (0.5 if kg else 1e-6):      # half a kg of rounding is not worth another run
                self.prog.update(finished=True, missing=[])
                self.say(f"DONE: {done:,.0f} kg {T_OUT} made" if kg else f"DONE: {done:.0f} x {T_OUT} built"); return True
            pend = self.pending_of(J)
            for n in self.capped - ({T_OUT} if kg else set()):      # small running jobs of a capped type add stacks the game will ignore: count the biggest only
                big = [m["quantity"] for j in J.values() if j and j.get("state") != "ready" for m in j.get("makes", []) if m["type_name"] == n]
                if n in pend: pend[n] = max([q for q in big if q > self.cap_min[n]] or [0])
            left = qty - self.counted(self.at)      # a running job already making the target counts (was: planned a 2nd Nursery)
            steps, missing, _ = self.plan(have, pend, t_rid, left) if left > (0.5 if kg else 1e-6) else ([], [], None)
            if any(r != t_rid and self.REC[r]["kind"] != "refine" and self.out_name(r) in self.capped for _, r, _ in steps):
                # still short of a type past the stack cap: plan it as the one stack that will count
                steps, missing, _ = self.plan(self.plan_have, pend, t_rid, left)
            need = {}
            for _, r, n in steps: need[r] = need.get(r, 0) + n
            self.prog.update(left=need, missing=[{"what": w, "short": sh, "hint": h} for w, sh, h, _ in missing])
            idle = self.idle_of(J)
            started, again = self.start_steps(steps, have, idle, need, self.prog, pend, t_rid)
            if not again and not self.no_ahead: started_ahead, again = self.ahead(idle, need, bool(missing))
            else: started_ahead = 0
            later = {m for n, p in self.progs.items() if n > self.at or n in self.open for m in p["jobs"]}      # jobs for later items don't bring this one closer
            running = any(j and j.get("state") != "ready" for m, j in J.items() if m not in self.skip and m not in later) or started
            if not running and missing:
                self.last_shopping = self.shopping(missing, items)
                if time.time() > end:
                    self.say("STUCK - gave up waiting for materials. Short:")
                    for w, sh, h, _ in missing: self.say(f"   {w}: {sh:,.1f} ({h})")
                    self.waiting = None; return False
                if not self.waiting:      # say it once, then keep checking the hold every round
                    self.say("waiting for materials (checks the hold every 30 s; mine or loot and it carries on). Short:")
                    for w, sh, h, _ in missing: self.say(f"   {w}: {sh:,.1f} ({h})")
                self.waiting = "waiting for materials"
            else:
                if self.waiting: self.say("materials arrived: carrying on")
                self.waiting = None
            if time.time() > end: self.say("time up"); self.waiting = None; return False
            if again: continue
            if started or started_ahead: J = self.read_jobs()     # the Facilities tab shows the new jobs now, not next round
            left = [j.get("seconds_left") or ROUND_S for j in J.values() if j and j.get("state") != "ready"]
            self.wait(max(5, min(ROUND_S, (min(left) + 2) if left else ROUND_S)))

    def run_queue(self, queue, minutes=240, keep=False, on_item=None, goals=None, opens=()):
        """queue = [(rid, qty)], built in order, with idle facilities already working on the next ones (ahead); stops at the
        first one that gets stuck. opens = indexes of open-ended items: made from what the others leave over, and after them
        until minutes are up. Returns how many finished."""
        end = time.time() + minutes * 60; self.open, self._grow = tuple(opens), {}
        self.last_shopping = None; self.progs = {}
        self.far, self.far_job, self._collect_msg = set(), set(), {}      # each run gives them another chance
        self.queue, self.goals, self.at = list(queue), goals, 0
        for n, (rid, qty) in enumerate(queue):
            if n in self.open: continue
            self.at, self.no_ahead = n, False
            self.prog = self.progs.setdefault(n, self.new_prog())
            self.goal = (self.out_name(rid), goals[n] if goals else {})
            if self.goal[1]: self.say(f"stats wanted for {self.goal[0]}: " + ", ".join(k + (" (top)" if v > 1 else "") for k, v in self.goal[1].items()))
            if on_item: on_item(n)
            if len(queue) > 1: self.say(f"===== queue {n + 1}/{len(queue)}: {qty}{' kg' if self.by_kg(rid) else ' x'} {self.out_name(rid)} =====")
            if not self.build(rid, qty, minutes, keep):
                rest = [x for i, x in enumerate(queue) if i > n and i not in self.open]
                if rest: self.say("queue stopped; not started: " + ", ".join(f"{q} x {self.out_name(r)}" for r, q in rest))
                return n
        if self.open:
            if on_item: on_item(None)
            self.run_open(end, keep)
        elif len(queue) > 1: self.say("QUEUE DONE")
        return len(queue)

    # ---------- refuel: fill the ship's tank from the fuel in cargo (the HUD fuel widget's Load) ----------
    @staticmethod
    def tank_room(v):
        """kg still free in the online tanks, from each tank's own reading (fuel_capacity can lag behind)."""
        t = [x for x in (v.get("fuel_tanks") or []) if x.get("online", True)]
        if t: return sum(max(0, (x.get("capacity") or 0) - (x.get("fuel") or 0)) for x in t)
        return max(0, (v.get("fuel_capacity") or 0) - (v.get("fuel") or 0))

    def refuel_all(self):
        """Fill every tank. One call goes tank by tank, so a big load can outlast the game's reply (10 s): no reply is not a
        refusal, the tanks say what went in. Keeps loading until no tank has room or a load gains nothing."""
        v = self.call("get_vitals")
        if not (v.get("fuel_tanks") or v.get("fuel_capacity")):
            self.say("refuel: the game gave no fuel tank reading"); return 0
        start = fuel = v.get("fuel") or 0
        totals = {}
        for i in self.call("list_cargo").get("items", []):
            if i.get("is_fuel"):
                t = totals.setdefault(i["type_id"], [i["type_name"], 0]); t[1] += i["quantity"]
        if not totals:
            self.say(f"refuel: no fuel in cargo (tank {fuel:,.0f}, room {self.tank_room(v):,.0f} kg)"); return 0
        room = self.tank_room(v)
        for tid, (name, qty) in sorted(totals.items(), key=lambda kv: -kv[1][1]):   # the fuel you carry most of first
            got = 0
            for _ in range(40):   # repeat while it gains
                self.check()
                if room < 1 or qty - got < 1: break      # full, or that fuel is used up
                r = self.call("refuel", type_id=tid, amount=0)
                why = str(r.get("message") or r.get("code") or "").lower()
                late = bool(r.get("code")) and ("deadline" in why or "may or may not" in why)
                if late: self.say(f"   {name}: the game hasn't answered yet, watching the tanks")
                elif r.get("code"):
                    if "CustomNotify" in json.dumps(r) or r["code"] == "other_fuel":
                        self.say(f"{name} not loaded: the game refused it, most likely because the tanks with room hold another fuel (one fuel per tank)")
                    elif r["code"] != "tank_full": self.say(f"refuel with {name} refused: {r.get('message') or r.get('code')}")
                    break
                want = r.get("requested") or 0
                now, still = fuel, 0
                for _ in range(60 if late else 15):   # the load lands a few seconds after the call (pending): wait for it, 1 read per 2 s
                    self.wait(2)
                    v = self.call("get_vitals"); n = v.get("fuel") or now
                    still = still + 1 if n <= now + 0.5 else 0
                    now = n
                    if (want and now >= fuel + want - 1) or (still >= (5 if late else 3) and now > fuel) or still >= (8 if late else 5): break
                if now <= fuel + 0.5:
                    if late: self.say(f"   {name}: nothing arrived; close any open dialog in the game and try again")
                    break
                self.say(f"   loaded {now - fuel:,.0f} kg {name}"); got += now - fuel
                fuel, room = now, self.tank_room(v)
            if room < 1: break
        self.say(f"refuel: {start:,.0f} -> {fuel:,.0f} kg" + ("  (every tank full)" if room < 1 else f"  ({room:,.0f} kg room left)"))
        self.read_cargo()
        return fuel - start

    # ---------- scoop: pick up loose piles (ore knocked loose, salvage, cut debris pieces) ----------
    def scoop(self, rng):
        self.say(f"scooping everything loose within {rng / 1000:g} km")
        n, skipped = 0, set()
        try:
            while True:
                self.check()
                piles = [o for o in self.call("list_nearby", distance=rng).get("objects", [])
                         if is_pile(o) and str(o["ball_id"]) not in skipped and o.get("distance", 1e18) <= rng]
                if not piles: break
                c = self.call("list_cargo").get("containers", [])
                if sum(x.get("free", 0) for x in c) < 1: self.say("hold full: stopping"); break
                p = min(piles, key=lambda o: o["distance"]); b = p["ball_id"]
                if p["distance"] > TAKE_M:
                    self.call("fly_to", ball_id=b, distance=1500, go_around=True)
                    try:
                        for _ in range(90):   # ~3 min at 78 m/s covers 10 km
                            self.wait(2)
                            if self.call("get_direction", ball_id=b).get("distance", 1e18) < TAKE_M: break
                    finally:
                        self.call("stop")
                r = self.call("take", ball_id=b)
                name = p.get("type_name") or p.get("name") or "pile"
                if r.get("code"):
                    m = str(r.get("message") or r.get("code"))
                    if any(w in m.lower() for w in ("full", "cargo", "capacity", "room")): self.say("hold full: stopping"); break
                    self.say(f"  could not take {name}: {tidy(m)}"); skipped.add(str(b)); continue
                n += 1; self.say(f"  took {name} ({p['distance'] / 1000:.1f} km)"); self.wait(2)
        finally:
            self.read_cargo()
            self.say(f"scooped {n} pile{'s' if n != 1 else ''}")
        return n
