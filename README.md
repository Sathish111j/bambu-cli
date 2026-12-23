# bambu-cli

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![macOS](https://img.shields.io/badge/platform-macOS-lightgrey)

Command-line slicing with **Bambu Studio** and LAN control of **Bambu Lab printers** — built for the
A1 mini, works with any Bambu printer profile. It drives the Bambu Studio you already have installed and
shares projects and presets with the desktop app, so you can script a job, look at it in the app, tweak it,
and print it.

**Made for AI coding agents too.** Any AI tool that can use a terminal — [Claude Code](https://claude.com/claude-code),
[OpenAI Codex](https://openai.com/codex/), Cursor, Gemini CLI and others — gets direct access to Bambu Studio through
this CLI. Just ask in plain words — *"slice this bracket in PETG, stronger walls, two copies, and show it to me in
Bambu Studio"* — and the agent runs the commands, opens the result in the app for you to check, and can send it to
the printer when you say so. See [Using with AI agents](#using-with-ai-agents).

```bash
bambu slice model.stl --filament "PETG HF" --process "0.16mm Optimal" --copies 2
bambu project a.stl b.stl --filament "PLA Basic" --filament "PLA Basic" \
      --color "#FFFFFF" --color "#FF0000" --obj 2:filament=2 --open   # two colours, opens in the app
bambu print model.gcode.3mf          # upload + start (asks first)
bambu status --watch
```

> **Not affiliated with Bambu Lab.** "Bambu Lab" and "Bambu Studio" are trademarks of their owner.
> This tool calls the Bambu Studio application installed on your Mac; it does not include or modify it.

> **Upgrading from 0.1.0 or 0.2.0?** Don't print files sliced with them: they lack the printer's own start G-code.
> Run `bambu project-repair your-projects/*.3mf`, then slice again. Details in the [changelog](CHANGELOG.md).

## Features
- **Slice** STL / 3MF / STEP / OBJ into printer-ready `.gcode.3mf` files with time, filament and a preview.
- **Every setting** from the app's tabs (600+) via `--set key=value`; search 2,300+ presets.
- **Per-object control**: a filament/colour per object, per-object settings, exact placement, mirror,
  X/Y/Z rotation, multiple plates, merge, skip — or a whole job in one JSON layout file.
- **Prepare-tab tools without the app**: modifiers, negative parts, support blockers, height ranges, variable layer
  height, pauses and colour changes, painting, cut, boolean, text, split, simplify.
- **Calibration prints** and a **layer view** (list layers or draw one as an image).
- **Works with the desktop app**: open results in Bambu Studio, use and create presets that appear in its
  dropdowns, and slice projects you edited there.
- **Printer control over LAN**: find printers, status, print, pause/resume/stop, skip objects, AMS, temperatures, fans,
  axes, calibration, options, files, camera.
- **AI-agent friendly**: `--json` output, clear error messages, JSON layout files, and confirmation before
  anything touches the printer.

## Using with AI agents
bambu-cli turns Bambu Studio into something an AI assistant can operate from the terminal. Install it, open your
AI tool in a folder with your models, and talk to it:

| You say | The agent runs (roughly) |
|---|---|
| "Will this fit on my A1 mini?" | `bambu model-info part.stl` |
| "Slice it in PETG with 4 walls and 25% gyroid infill" | `bambu slice part.stl --filament "PETG HF" --set wall_loops=4 --set sparse_infill_density=25% --set sparse_infill_pattern=gyroid` |
| "Make the logo white and the base black" | `bambu project base.stl logo.stl --filament "PLA Basic" --filament "PLA Basic" --color "#000000" --color "#FFFFFF" --obj 2:filament=2 --open` |
| "Show me in Bambu Studio" | `bambu open part.3mf` (you see and can edit it in the app) |
| "How long will it take and how much filament?" | `bambu --json info part.gcode.3mf` |
| "Save these settings as my 'Strong PETG' preset" | `bambu preset save process "Strong PETG" --based-on "0.20mm Standard @BBL A1M" --set wall_loops=4` |
| "Print it" | `bambu print part.gcode.3mf` — asks you to confirm first |

The loop that works best: **the agent prepares → you look in Bambu Studio and adjust → you save → the agent
slices and prints**. Freehand painting is easier in the app; the agent picks up your saved project with those edits
intact.

**For agents:** read [AGENTS.md](AGENTS.md) — it lists the commands, the `--json` output, the layout-file format and
the safety rules (never start a print or send G-code without the user's explicit OK).

## Requirements
- macOS with [Bambu Studio](https://bambulab.com/en/download/studio) installed in `/Applications`
  (tested with 2.9.2)
- Python 3.10+ and [uv](https://docs.astral.sh/uv/) (or pip)
- For printer commands: a Bambu printer on the same network with LAN mode enabled (see below)

## Install
```bash
uv tool install git+https://github.com/Sathish111j/bambu-cli
bambu --help
```
or from a clone: `git clone https://github.com/Sathish111j/bambu-cli && cd bambu-cli && uv tool install -e .`

## Quick start
```bash
bambu model-info part.stl                    # size, fits the bed?, watertight?
bambu slice part.stl                         # uses the printer/filament/quality selected in the app
bambu info part.gcode.3mf                    # print time, grams, layers
bambu settings process infill                # find setting names
bambu slice part.stl --set sparse_infill_density=25% --set wall_loops=3 --open
```

## How the app and the CLI work together
Bambu Studio has no remote-control API, so they share **files**:

| Shared thing | CLI → app | App → CLI |
|---|---|---|
| **Projects (.3mf)** | `bambu project … --open` builds a project and opens it in the app | Edit/paint in the app, **File → Save**, then `bambu slice` / `bambu print` the saved .3mf — its settings are used |
| **User presets** | `bambu preset save` → appears in the app's dropdowns (restart the app if it's open) | Presets you save in the app are usable by name: `--process "My preset"` |
| **Current selection** | — | With no options, the CLI uses the printer / filament / quality selected in the app |

Settings priority: explicit options (`--set`, `--filament` …) → settings saved in a `.3mf` project → app's current selection → A1 mini defaults.

Typical flow: CLI builds the project → you check and tweak it in Bambu Studio → save → `bambu print project.3mf`
(or press **Print** in the app — both work).

## Commands

### Slicing
| Command | What it does |
|---|---|
| `bambu slice FILES…` | STL / 3MF / STEP / OBJ → printable `.gcode.3mf` + preview PNG + time & grams |
| `bambu project FILES…` | Same options, but builds an unsliced project to open/edit in the app |
| `bambu open FILE` | Open any model / project / sliced file in Bambu Studio |
| `bambu info FILE.gcode.3mf` | Print time, filament, layers, plates |
| `bambu preview FILE.gcode.3mf` | Save the plate preview image |
| `bambu profiles machine\|process\|filament [words] [--printer "A1 mini"]` | Search the 2,300+ presets |
| `bambu settings process [words]` | Show setting names + values (to use with `--set`) |
| `bambu preset list / show / save / delete` | User presets shared with the app |
| `bambu layers FILE.gcode.3mf [--layer N \| --z MM] [-o l.png]` | List layers with their features and events, or draw one |
| `bambu export-gcode FILE.gcode.3mf` | Save the plain `.gcode` |
| `bambu app` | App's current selection, whether it's running, preset counts |

Slice/project options: `--printer`, `--process`, `--filament`, `--plate-type textured|smooth|cool|engineering|supertack`,
`--set KEY=VALUE` (repeatable; `KEY=@file` reads a file), `--plate N` (slice one plate), `--arrange`, `--orient`,
`--allow-rotations`, `--copies N`, `--scale F`, `--rotate DEG`, `--no-orient`, `--no-arrange`,
`--name`, `-o DIR`, `--open`, `--app-settings`, `--no-app-defaults`. Add `--json` before the command for machine-readable output.

### Per-object control, colours, plates
Objects are numbered in the order you give the models (1, 2, 3 …).

| Goal | Example |
|---|---|
| **Multi-colour** — one filament/colour per object (AMS lite: up to 4) | `bambu slice a.stl b.stl --filament "PLA Basic" --filament "PLA Basic" --color "#FFFFFF" --color "#FF0000" --obj 2:filament=2` |
| **Per-object settings** | `--obj "2:sparse_infill_density=100%;wall_loops=5"` (any print setting; copies of model 2 get it too) |
| **Exact position** (object centre on the bed, mm; A1 mini bed is 180 × 180) | `--obj "1:x=40;y=40" --obj "2:x=130;y=130"` |
| **Mirror / rotate** | `--mirror x` (all) or `--obj 2:mirror=x`; `--rotate-x 90`, `--rotate-y 45`, `--rotate 30` (Z) |
| **Multiple plates** | `--obj 3:plate=2 --obj 4:plate=2` (plates with no x/y are auto-arranged) |
| **Merge** models into one multi-part object | `--merge` |
| **Skip objects** when slicing a project | `bambu slice project.3mf --skip 2,3` |
| **Model info** (size, fits the printer?, volume, triangles, watertight) | `bambu model-info part.stl` |
| **Export STL** | `bambu export-stl project.3mf -o out` (merged) or `--separate` (one per object) |

Per-object **filaments and settings keep auto-orient and auto-arrange** — use them on hundreds of parts and Bambu still
packs them over as many plates as needed (the tool arranges, writes the per-object options into the project, and with
several colours arranges once more so the prime tower gets room). Exact **x/y and plate** numbers switch to fixed
placement instead: on one plate give x/y for **every** object or for **none**. Exact placement and mirroring single
objects need STL, OBJ or STEP models.
With 2+ filaments the prime tower is placed automatically in a free corner (override with `--set wipe_tower_x=… --set wipe_tower_y=…`).

**Layout file** — describe a whole job in JSON (`bambu slice --layout job.json` or `bambu project --layout job.json --open`):
```json
{
  "filaments": [{"preset": "PLA Basic", "color": "#FFFFFF"}, {"preset": "PLA Basic", "color": "#F72323"}],
  "objects": [
    {"model": "cube.stl", "x": 50, "y": 90, "filament": 1},
    {"model": "cube.stl", "x": 130, "y": 90, "filament": 2, "mirror": "x",
     "settings": {"sparse_infill_density": "100%", "wall_loops": 4}},
    {"model": "cube.stl", "plate": 2, "copies": 2, "filament": 2}
  ]
}
```
See `examples/layout-example.json`. Model paths are relative to the layout file.

### Editing a saved project
These change the project in place (or write `-o new.3mf`) and keep the layout. Objects are numbered as
`bambu project-info` shows them. Positions for parts and painting are mm from the object's left-front-bottom corner.

| In the app | Command |
|---|---|
| Object list, plates, settings | `bambu project-info car.3mf` |
| Global setting | `bambu project-set car.3mf --set enable_support=1` |
| Move, rotate, scale, mirror, rename, don't print | `--obj "3:x=40;y=60;rotate_z=45;scale=1.2;mirror=x;name=wheel;printable=0"` |
| Object settings and filament (`KEY=` resets) | `--obj "3:filament=2;wall_loops=4;brim_type="` |
| Plate name, bed, print order | `--plate-set "2:name=Wheels;print_sequence=object;bed_type=smooth"` |
| Clone, delete, plates | `--clone 3:4`, `--delete 5,6`, `--add-plate`, `--delete-plate 4` |
| Modifier, negative part, support blocker/enforcer | `bambu part-add car.3mf --obj 1 --type modifier --box 20x20x5 --at 10,10,2 --set sparse_infill_density=100%` |
| Remove a part | `bambu part-remove car.3mf --obj 1 --part 2` |
| Height range modifier | `bambu height-range car.3mf --obj 1 --from 5 --to 10 --set wall_loops=5` |
| Variable layer height | `bambu layer-height car.3mf --obj 1 0-5=0.2 5-12=0.08` |
| Pause, filament change, G-code at a height | `bambu layer-event car.3mf --pause-at 8 --filament-at 12:2` |
| Paint supports, seams, fuzzy skin, colour | `bambu paint car.3mf support --obj 1 --facing down --z 5-20`, `bambu paint car.3mf color --obj 1 --filament 2 --z 10-12` |
| Fix projects from bambu-cli ≤ 0.2.0 | `bambu project-repair *.3mf` |

### Editing models
| In the app | Command |
|---|---|
| Cut, with alignment pegs | `bambu cut part.stl --at 20 --peg 10,10 --peg 40,10` |
| Mesh boolean | `bambu boolean difference body.stl hole.stl -o out.stl` |
| Text, emboss, engrave | `bambu text "Hello" --on part.stl --face front --size 8 --engrave` |
| Split to objects | `bambu split parts.stl -o out` |
| Simplify | `bambu simplify scan.stl --tolerance 0.05` |
| Add primitive | `bambu shape cylinder 10x20` |

### Calibration prints
`bambu calibrate temp|flow|pa|speed|vfa [--from A --to B --step S] [--slice]` builds the app's calibration models and
prints a table saying which height or tile has which value. The speed and VFA towers have a seam (the app prints them
in spiral mode). Save the result with `bambu preset save filament …`.

Troubleshooting: `BAMBU_CLI_DEBUG=1` keeps the engine's inputs, command and log; `BAMBU_CLI_TIMEOUT` (default 900 s) stops a stuck run.

### Printer (LAN mode, **not yet verified on a real printer**)
Commands follow Bambu Studio's source code and are tested against a simulated printer only. If one fails on yours,
please open an issue.

| Command | What it does |
|---|---|
| `bambu printer discover` | Find printers on your network (IP, serial, model) |
| `bambu printer add --ip IP --serial SN --code CODE` | Save the printer (details on its screen; stored in `~/.config/bambu-cli/printers.json`, mode 600) |
| `bambu printer list` / `default NAME` / `remove NAME` | Manage saved printers; `bambu -p NAME …` uses another one |
| `bambu status [--watch] [--raw]` | State, progress, layer, time left, temperatures, fan, errors |
| `bambu print FILE [--plate N] [--ams \| --ams-map 1,3] [--timelapse] [--no-level]` | Slice if needed → check → upload → start. Asks for confirmation |
| `bambu print-stored NAME` | Start a file that's already on the printer |
| `bambu pause` / `resume` / `stop` | Control the running print (`stop` asks first) |
| `bambu skip 2,3 --file part.gcode.3mf` | Stop printing some objects, continue the rest |
| `bambu ams list` / `load N` / `unload` / `set N "PLA Basic" --color "#FF0000"` / `read N` | AMS trays and spools (1–4 = AMS 1, 5–8 = AMS 2 …) |
| `bambu temp --nozzle C --bed C`, `bambu fan part\|aux\|chamber PCT` | Temperatures (0 = off) and fans |
| `bambu home`, `bambu jog --z 10`, `bambu extrude 20` | Move the axes, push filament (ask first; refused while printing) |
| `bambu light on\|off`, `bambu speed silent\|standard\|sport\|ludicrous` | |
| `bambu calibrate-printer [bed-leveling vibration …]` | The printer's own calibration |
| `bambu option NAME on\|off` | Sound, auto-recovery, spaghetti detection, auto-refill, … (`--help` lists them) |
| `bambu clear-error`, `bambu firmware` | Dismiss an error; firmware versions |
| `bambu upload FILE`, `files`, `download NAME`, `delete NAME` | Printer storage |
| `bambu snapshot [-o photo.jpg]` | Camera photo (A1 and P1 series) |
| `bambu gcode "G28"`, `bambu raw '{"print":{"command":"pause"}}'` | Advanced (ask first) |

Printer setup: on the printer enable **LAN Only Mode** and **Developer Mode** (required since 2025 for third-party
local control; the Bambu Handy cloud features stop working in this mode). Connect it to **2.4 GHz** Wi-Fi.
If the Mac firewall is on, allow Bambu Studio incoming connections.

## App option → CLI setting
Every option on the app's settings tabs is a named setting; `bambu settings process <word>` finds it.

| App (Prepare → settings) | CLI key | A1 mini default |
|---|---|---|
| Quality → Layer height | `layer_height` | 0.2 |
| Quality → First layer height | `initial_layer_print_height` | 0.2 |
| Quality → Line width | `line_width` | 0.42 |
| Quality → Seam position | `seam_position` (aligned/nearest/back/random) | aligned |
| Quality → Ironing | `ironing_type` (no ironing/top/topmost/solid) | no ironing |
| Strength → Wall loops | `wall_loops` | 2 |
| Strength → Top / bottom shell layers | `top_shell_layers` / `bottom_shell_layers` | 5 / 3 |
| Strength → Sparse infill density | `sparse_infill_density` (e.g. `25%`) | 15% |
| Strength → Infill pattern | `sparse_infill_pattern` (grid/gyroid/cubic/…) | grid |
| Speed → Outer / inner wall | `outer_wall_speed` / `inner_wall_speed` | 200 / 300 |
| Speed → Sparse infill / travel | `sparse_infill_speed` / `travel_speed` | 270 / 700 |
| Support → Enable support | `enable_support` (0/1) | 0 |
| Support → Type | `support_type` (normal(auto)/tree(auto)/…) | tree(auto) |
| Support → Threshold angle | `support_threshold_angle` | 30 |
| Others → Brim width | `brim_width` | 5 |
| Others → Raft layers | `raft_layers` | 0 |
| Others → Spiral vase | `spiral_mode` (0/1) | 0 |
| Others → Fuzzy skin | `fuzzy_skin` (none/external/all) | none |
| Others → Prime tower | `enable_prime_tower` (0/1) | 1 |
| Filament → Nozzle temperature | `nozzle_temperature` | 220 (PLA Basic) |
| Filament → Bed temp (textured plate) | `textured_plate_temp` | 65 |
| Filament → Max fan speed | `fan_max_speed` | 80 |
| Filament → Flow ratio | `filament_flow_ratio` | 0.98 |
| Filament → Max volumetric speed | `filament_max_volumetric_speed` | 21 |

### What still needs the app
- Freehand brush painting, and painting by picking single faces (`bambu paint` selects by direction, height or box).
- Cut connectors other than plain pegs (dowels, snaps, dovetails); SVG import; text along curved surfaces.
- The retraction calibration tower, and the automatic calibrations that measure with a lidar or camera.
- The live 3D view and live video, firmware updates, and anything through Bambu's cloud: account, remote printing,
  MakerWorld, print history.

## Troubleshooting
| Problem | Fix |
|---|---|
| `Bambu Studio not found` | Install it in `/Applications`, or set `BAMBU_STUDIO_APP=/path/to/BambuStudio.app` |
| A slice seems stuck | Runs stop after `BAMBU_CLI_TIMEOUT` seconds (default 900). Re-run with `BAMBU_CLI_DEBUG=1` to keep the engine's inputs, command and log |
| `Found G-code outside of the printable area` with several colours | Move the prime tower: `--set wipe_tower_x=120 --set wipe_tower_y=20` |
| New preset doesn't show in the app | Restart Bambu Studio (it reads presets at start-up) |
| Files open in a new Bambu Studio window | Turn on **Preferences → General → Single instance** in Bambu Studio |
| `… lacked the printer's own start/end G-code` | The project is from bambu-cli ≤ 0.2.0: `bambu project-repair FILE.3mf` |
| Printer commands time out | Check the IP, LAN Only + Developer Mode, same network, and the 8-digit access code |

## Development
```bash
uv venv && uv pip install -e ".[dev]"
uv run pytest -q -n auto    # slicing tests run when Bambu Studio is installed, otherwise they skip
uv run ruff check src tests && uv run mypy src --ignore-missing-imports
```
See [CONTRIBUTING.md](CONTRIBUTING.md) and the [changelog](CHANGELOG.md).

## License
[MIT](LICENSE)

## Known Bambu Studio CLI quirks handled
- Output must be a bare file name with the working dir = output dir (else "Unable to open … .tmp").
- Without `curr_bed_type` the CLI assumes a Cool Plate and rejects PETG/ABS → default `textured`.
- `--repetitions` is rejected and `--clone-objects` writes broken XML → copies are made by loading the model N times.
- Exported projects copy every global setting onto each object with unescaped quotes → `clean_project()` removes
  the duplicates (so objects follow the app's global settings), keeps real per-object overrides, and escapes the rest.
- The exporter shortens AMS-drying lists, so the app showed the filament preset as modified (`*`) → restored.
- Assemble-list positions offset the mesh's own coordinates and copies in one entry accumulate → each object gets
  its own entry, with the offset computed from its bounding box.
- Bambu's default prime-tower spot (back-left) runs off the A1 mini bed → moved to a free corner per plate.
- A killed engine run makes macOS show an invisible "reopen windows?" alert that hangs every later run →
  the tool turns off window restoration for Bambu Studio (`ApplePersistenceIgnoreState`).
- Preset files are split into templates listed under `include`; the printer's start G-code lives there.
- `--scale` scales around the model's middle without putting it back on the bed → done on the mesh instead.
- STEP files are refused → meshed first (0.01 mm tolerance).
- Height ranges crash the engine unless they name `layer_height` and `extruder` → always written.
- A variable-layer-height profile is ignored unless it starts with the first layer's height → always does.
- Empty plates make it refuse a project → left out.
- `printer_model_id` stays empty in sliced files → filled in as the app does.
