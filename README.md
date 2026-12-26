# CRAFT//GHOST

Tell it what you want to build in **EVE Frontier**. It works out the whole chain, from refining ore to printing the parts to assembling the module, runs it on your ship's printers, processors and assemblers, and tells you which ore to mine for whatever you're short.

It works through **Ghost Protocol**, CCP's official API for outside programs, which ships with the game. It does not read game memory, inject input or touch network traffic. Everything it does goes through Ghost Protocol, and only after you click **Allow** in the game.

## What it does

- **Queue:** search for what to build and click to add it. Set how many runs with − / +; the line under it says how much that makes (5 runs of Coolant → 50 units). Reorder with ▲ / ▼. The queue is built top to bottom. While an item is still printing, idle facilities already start on the next ones, using only what it leaves over. Items are counted by the jobs that make them, not by what is in your hold, so you can use, fit or store them while the build goes on. If one item gets stuck, the queue stops there and says why.
- **Open-ended (∞):** press ∞ on a queue item (Coolant, C-Fuel, ammo…) to keep making it instead of a set amount. Search for **Refine all ore** or **Refine all salvage** to refine whatever comes into your hold. Items with an amount go first; open-ended ones use what those leave over, and keep going until the time limit or Stop. While you mine, small amounts are gathered into bigger jobs (up to about 5 minutes).
- **Plan:** shows every step for the whole queue and, in the Shopping tab, lists the ore to mine, **after what you already carry**. Earlier items in the queue use things up first. One unit of ore gives all its materials at once, so it picks the fewest ores that cover every shortfall. It prefers rocks you can see over ores that only come in pockets (Noble, Clinker…), and says which rocks hold each ore and roughly how many m³ that is. Everything short or improvable shows the three best regoliths when that many exist: when few give the best material, the next best materials fill the list, with what they do to the stats. Loot is listed apart.
- **Stats:** press **Stats** on a queue item to pick what it should be good at (Leap Thrust, Range, Self-Discharge…). Click a stat once for wanted, twice for must have (★): the plan then asks for the best material you can mine, even when you carry something that would do. With none picked, all count the same. The plan then uses the best material you carry enough of, following the game's production formulas through every part, and the build uses that same material.
- **Better materials:** the Plan tab warns when another material would make a better item, with how much each stat changes and what to mine for it. The Shopping tab lists that ore as optional. When you're short anyway and have picked stats, the shopping list asks for the best material for them instead of the least mining. Changing a stat after planning updates both tabs. The formulas come with the app (`stats-data.json`), so after a game patch they can be out of date until the app is updated.
- **Attributes:** two stacks of one material can carry different attributes (C-Salt from a young rift lacks Entanglement), so every stack is followed on its own. For ore in your hold, the game's own preview says how much it gives and which attributes come out; ore you still have to find is an estimate.
- **Fuel:** queue C-Fuel and D-Fuel by the kg, or press Max for the most your ready ingredients can make. C-Fuel is refined from Crude Matter in whole runs of 30, and the C-Salt that comes out counts for later items in the queue.
- **Checklist:** while the queue is built, the Plan tab checks off each step. A step is done when the newest plan against your real hold needs no more of it and none of its jobs are running, so things you loot or already had count too.
- **Build queue:** starts every step that can run on an idle facility, deepest first (refining before printing), and collects finished jobs. Every stack rolls its own stats, parts included (two Thruster Chamber stacks can give different Thrust), and the game blends every stack it's given in proportion to size. So before each job it asks the game to preview the stacks you hold for every input (each one that covers the job alone, or when none can, the best ones topped up with the biggest) and uses whichever gives the **best stats**. Each stat is weighed the right way round (the game marks a change better or worse). The log says what it picked and by how much.
- **Hold full:** when a finished job won't fit, it can drop leftover minerals nothing in the plan needs (Olivine, Pyroxene…) into **one** can, or with **Keep all** it waits for room.
- **Scoop 2.5 / 5 / 10 km:** picks up every loose pile in range, nearest first: ore your lasers knocked loose, salvage, and cut debris pieces. It flies closer to anything out of take range. Rocks, rifts, jet cans and wrecks are left alone, so your own leftover cans stay put. It ends when nothing is left, the hold is full, or you press **Stop**.
- **Refuel all:** loads the fuel in your cargo into the ship's tank until it's full, as the HUD fuel widget's Load does. It starts with the fuel you carry most of.
- **Facilities:** what each printer, processor and assembler is doing and how long it has left. **Leave alone** keeps builds off a facility, for example one you're using to store something.

It's light on the game: one cargo read and one industry read every 30 seconds, whether it's building or idle.

## Getting started

1. In the game, turn on **Settings > GHOST PROTOCOL > Allow external programs**.
2. Download **GhostCraft.exe** from [Releases](../../releases) and run it.
3. Press **Pair with game** and click **Allow** in the game. It asks to read your ship and cargo (`observe`), run industry jobs (`industry`), take piles and jettison leftovers (`cargo`), and fly to piles (`nav`).

Your queue and settings are kept in `%LOCALAPPDATA%\GhostCraft`.

The window loads its typefaces from Google Fonts. Offline, it uses fonts already on your PC.

## Several game clients

If you run more than one game client, a button for each logged-in character appears in the title bar. Click one to have the app work for that client. Its facilities, hold and plan are read again for the new ship. You can't switch while a build, plan or scoop is running, so stop it first. The app remembers your pick and follows that character after a relog. Pair each character once: select it, press **Pair with game**, and click **Allow** in that character's game window.

## Updates

The exe updates itself from this repo's newest release. At launch it downloads the new `GhostCraft.exe`, checks it against the SHA-256 GitHub publishes, swaps it in and restarts. While it runs, it checks every 3 hours and shows an **Update** button in the title bar. It never restarts on its own in the middle of a build. To turn updates off, start it with `--no-update` or put a `no-auto-update.txt` in `%LOCALAPPDATA%\GhostCraft`.

## Running from source

```
py -m pip install pywebview
py app.py          # the window
py server.py       # or just the page, on http://127.0.0.1:8775
```

Build the exe with `build.ps1` (needs `pyinstaller`).

## License

MIT
