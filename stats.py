"""What the materials do to a module's stats: the game's own production formulas, followed from the finished module
through its parts down to each material slot (the same data and method as the Ore to Module guide).

stats-data.json is cut from the guide's data by make_stats.py. After a game patch it can be out of date: a recipe that
no longer matches is skipped, and the planner then goes by amount alone, as it does for things without such stats."""
import json, math

LOWER = {"Duration", "Reactivation Delay", "Railgun Reactivation Delay", "Activation Cost", "Temperature Bonus", "Powergrid Usage",
         "Fuel Thermal Inefficiency", "Fuel Containment Burden", "Fuel Volatility", "Volatility", "Volatility Damage",
         "Active Fuel Rate Per Thruster", "Passive EM Signature", "Active EM Signature Multiplier", "IFF EM Bloom",
         "Beam Ramp Duration", "Asteroid Specialization Duration Multiplier", "Capacitor Need Bonus", "Power Draw",
         "Timing Jitter", "Capacitor Self-Discharge"}
MASS = 142


def interp(bp, x):
    if not bp: return None
    if x <= bp[0][0]: return bp[0][1]
    for (x0, y0), (x1, y1) in zip(bp, bp[1:]):
        if x <= x1: return y0 + (y1 - y0) * (x - x0) / ((x1 - x0) or 1)
    return bp[-1][1]


class StatBook:
    def __init__(self, path):
        D = json.load(open(path, encoding="utf-8"))
        self.P, self.TR, self.S, self.R, self.DER = D["props"], D["traits"], D["subs"], D["recipes"], D["der"]
        self.sid = {v["n"]: k for k, v in self.S.items()}
        self.pid = {}
        for k, v in self.P.items(): self.pid.setdefault(v["n"], int(k))
        self.fit, self.struct = set(D["fittable"]), set(D["struct"])
        self.by_out = {}
        for k, r in self.R.items():
            for i, o in enumerate(r["o"]): self.by_out.setdefault(o["n"], (k, i))
        self.first = dict(self.by_out)
        self._stats, self._typ = {}, {}

    def use(self, recipes):
        """Go by the recipes this ship really uses: {output name: recipe id}."""
        self.by_out = dict(self.first)
        for name, rid in recipes.items():
            r = self.R.get(str(rid))
            i = next((i for i, o in enumerate(r["o"]) if o["n"] == name), None) if r else None
            if i is not None: self.by_out[name] = (str(rid), i)
        self._stats, self._typ = {}, {}

    # ---------- the formulas ----------
    def mid(self, sid, pid):
        r = self.S[sid]["p"].get(str(pid))
        return (r[0] + r[1]) / 2 if r else None

    def usual(self, sid, slot):
        """A typical stack of this material carries every trait the slot asks for."""
        for t in slot.get("t", []):
            for pid, lo, hi in (self.TR.get(str(t)) or {}).get("w", []):
                v = self.mid(sid, pid)
                if v is None: return False
                e = 1e-6 * max(1, abs(v))
                if (lo is not None and v < lo - e) or (hi is not None and v > hi + e): return False
        return True

    def _choice(self, rid, slot, c):
        key = f"{rid}:{slot['i']}"; c["used"].add(key)
        sid = c["picks"].get(key)
        if sid in slot["c"]: return sid
        pool = [s for s in slot["c"] if self.usual(s, slot)] or slot["c"]
        ni = self.sid.get("Nickel-iron")
        return ni if ni in pool else pool[0]

    def _slot(self, rid, i, pid, c, depth):
        slot = next((s for s in self.R[rid]["s"] if s["i"] == i), None)
        if not slot: return None
        if "c" in slot: return self.mid(self._choice(rid, slot, c), pid) if slot["c"] else None
        return self._item(slot["item"], pid, c, depth + 1) if slot.get("item") else None

    def _item(self, name, pid, c, depth=0):
        if (name, int(pid)) in c["over"]: return c["over"][(name, int(pid))]
        if depth > 6 or name not in self.by_out: return None
        rid, oi = self.by_out[name]
        x = next((x for x in self.R[rid]["x"] if x["p"] == int(pid) and x["o"] == oi), None)
        if not x:
            d = next((d for d in self.DER if d["p"] == int(pid) and any(m[0] == name for m in d["mods"])), None)
            return self._der(d, name, c, depth + 1) if d and depth < 6 else None
        up = lambda v: 10 ** v if x.get("e10") and v is not None else v
        if x["op"] == "fixed": return up(x["fv"])
        if x["op"] == "propertyCube": return None
        def read(s):
            v = self._slot(rid, s[0], s[1], c, depth)
            if v is None or not s[3]: return v
            return math.log10(v) if v > 0 else None
        if x["op"] in ("breakpointTable", "preserve"):
            v = read(x["src"][0]) if x["src"] else None
            return None if v is None else up(v if x["op"] == "preserve" else interp(x.get("bp") or [], v))
        v = x.get("c") or 0
        for s in x["src"]:
            a = read(s)
            if a is None: return None
            v += (1 if s[2] is None else s[2]) * a
        return up(v)

    def _der(self, d, name, c, depth=0):
        """One stat of a finished module."""
        if d.get("rx"): return self._item(name, d["p"], c, depth)
        if name not in self.by_out: return None
        rid = self.by_out[name][0]; parts = []
        for tid, sp, coef, red, lg in d["t"]:
            T, vs = self.TR.get(str(tid)) or {"items": []}, []
            for s in self.R[rid]["s"]:
                v = None
                if "c" in s and tid in s["t"]:
                    if s["c"]: v = self.mid(self._choice(rid, s, c), sp)
                    elif s.get("ci") or T["items"]:
                        key = self.R[rid]["o"][0]["n"].split(" ")[0]
                        it = s["ci"][0] if s.get("ci") else next((x for x in T["items"] if key in x), T["items"][0])
                        v = self._item(it, sp, c, depth + 1)
                elif s.get("item") in T["items"] and s.get("item"): v = self._item(s["item"], sp, c, depth + 1)
                if v is not None: vs.append(v)
            v = (sum(vs) if red == "sum" else sum(vs) / len(vs)) if vs else None
            if v is not None and lg: v = math.log10(v) if v > 0 else None
            parts.append(None if v is None else (v, 1 if coef is None else coef))
        if None in parts:      # an input this module has no part for: the game keeps the listed value
            return next((m[1] for m in d["mods"] if m[0] == name), None) if any(parts) else None
        if d["op"] == "linearCombination": return (d.get("c") or 0) + sum(k * v for v, k in parts)
        if d["op"] == "multiply": return math.prod(v for v, _ in parts)
        return interp(d["bp"], parts[0][0]) if parts else None

    # ---------- what a build can be asked for ----------
    def _defs(self, item):
        """The stats of this item that its materials change."""
        if item in self._stats: return self._stats[item]
        out = []
        if item in self.by_out:
            ds = [d for d in self.DER if any(m[0] == item for m in d["mods"])]
            if item in self.fit or item in self.struct:
                rid, oi = self.by_out[item]; have = {d["p"] for d in ds}
                ds += [{"rx": 1, "p": x["p"], "n": self.P[str(x["p"])]["n"], "u": self.P[str(x["p"])]["u"]} for x in self.R[rid]["x"]
                       if x["o"] == oi and x["p"] != MASS and x["p"] not in have and x["op"] not in ("fixed", "propertyCube")]
            for d in ds:
                c = self._ctx({}); v = self._der(d, item, c)
                if v is not None and any(self._moves(item, d, k) for k in c["used"]) and d["n"] not in [x["n"] for x in out]: out.append(d)
        self._stats[item] = out
        return out

    def _moves(self, item, d, key):
        rid, i = key.split(":"); slot = next(s for s in self.R[rid]["s"] if s["i"] == int(i))
        vs = [self._val(d, item, self._ctx({key: s})) for s in slot["c"]]; vs = [v for v in vs if v is not None]
        return len(vs) > 1 and max(vs) - min(vs) > 1e-6 * max(abs(max(vs)), abs(min(vs)))

    @staticmethod
    def _ctx(picks, over=None):
        return {"picks": picks, "over": over or {}, "used": set()}

    def _val(self, d, item, c):
        v = self._der(d, item, c)
        return 10 ** v if v is not None and d.get("rx") and self.P[str(d["p"])]["log"] else v

    def stats(self, item):
        """[{name, lower}]: what the stat picker offers. lower = less of it is better."""
        return [{"name": d["n"], "lower": d["n"] in LOWER} for d in self._defs(item)]

    def _wanted(self, item, goals):
        """[(stat, weight)]. Nothing picked: every stat counts the same, except on plain structural parts, whose numbers
        (density, stiffness) are not better or worse by themselves."""
        ds = self._defs(item); w = [(d, goals[d["n"]]) for d in ds if (goals or {}).get(d["n"])]
        return w or ([] if item in self.struct else [(d, 1) for d in ds])

    def values(self, item, picks, over=None):
        return {d["n"]: self._val(d, item, self._ctx(picks, over)) for d in self._defs(item)}

    def _score(self, item, goals, picks, over=None):
        """How much better than a typical build, summed over the wanted stats (0.05 = 5%), by weight."""
        t = self._typ.get(item)
        if t is None: t = self._typ[item] = self.values(item, {})
        s = 0.0; w = self._wanted(item, goals)
        for d, k in w:
            v, ref = self._val(d, item, self._ctx(picks, over)), t.get(d["n"])
            if v is None or not ref: continue
            s += k * (v - ref) / abs(ref) * (-1 if d["n"] in LOWER else 1)
        return s / (sum(k for _, k in w) or 1)

    def slot(self, rid, index, made):
        """The formula slot behind a recipe's 'any item' input, or None when the data doesn't match this game's recipe."""
        r = self.R.get(str(rid))
        if not r or not any(o["n"] in made for o in r["o"]): return None
        return next((s for s in r["s"] if s["i"] == index and s.get("c")), None)

    def rank(self, item, goals, rid, slot, mats, picks):
        """{material: score} for this slot when it changes a wanted stat of the item, else {}."""
        key, out = f"{rid}:{slot['i']}", {}
        c = self._ctx(picks)
        for d, _ in self._wanted(item, goals): self._der(d, item, c)
        if key not in c["used"]: return {}
        for m in mats:
            if self.sid.get(m) in slot["c"]: out[m] = self._score(item, goals, {**picks, key: self.sid[m]})
        return out if len(out) > 1 and max(out.values()) - min(out.values()) > 1e-6 else {}

    def compare(self, item, rid, slot, a, b, picks):
        """What changes in the item's stats with material b instead of a: [{name, pct, good}], biggest first."""
        key = f"{rid}:{slot['i']}"; va, vb = (self.values(item, {**picks, key: self.sid[m]}) for m in (a, b)); out = []
        for n, x in va.items():
            y = vb.get(n)
            if x and y is not None and abs(y - x) / abs(x) >= 0.005:
                out.append({"name": n, "pct": (y - x) / abs(x) * 100, "good": (y < x) == (n in LOWER)})
        return sorted(out, key=lambda s: -abs(s["pct"]))

    def score_part(self, item, goals, part, deltas):
        """Score of the finished item when this part comes out with these changes {property name: amount} from its listed values."""
        over = {}
        for n, dv in deltas.items():
            pid = self.pid.get(n); v = self._item(part, pid, self._ctx({})) if pid is not None else None
            if v is None: continue
            if self.P[str(pid)]["log"]:
                x = 10 ** v + dv
                if x <= 0: continue
                over[(part, pid)] = math.log10(x)
            else: over[(part, pid)] = v + dv
        return self._score(item, goals, {}, over)
