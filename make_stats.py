"""Developer tool: cut the Ore to Module guide's data down to what stats.py needs.  py make_stats.py <guide-data.json>"""
import json, re, sys
G = json.load(open(sys.argv[1], encoding="utf-8"))
made = {o["n"] for r in G["recipes"].values() for o in r["o"]}
struct = ["Girder", "Structural Plate"] + sorted(n for n in made if re.search(r" Shell$|^Exclave ", n))
out = {"props": {k: {"n": v["n"], "u": v.get("u") or "", "log": bool(v.get("log"))} for k, v in G["props"].items()},
       "traits": {k: {"n": v["n"], "w": v.get("w") or [], "items": v.get("items") or []} for k, v in G["traits"].items()},
       "subs": {k: {"n": v["n"], "p": v["p"]} for k, v in G["subs"].items()},
       "recipes": {k: {x: r[x] for x in ("n", "s", "o", "x")} for k, r in G["recipes"].items()},
       "der": G["der"], "fittable": G["fittable"], "struct": struct}
json.dump(out, open("stats-data.json", "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
