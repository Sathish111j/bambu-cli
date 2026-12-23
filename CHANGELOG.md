# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.3.0] - Unreleased

> **Don't print files sliced with 0.1.0 or 0.2.0.** They lack the printer's own start, end, filament-change and
> timelapse G-code. A generic start sequence was used instead; on the A1 mini it moves to Y200 on a 180 mm bed.
> Slice models again. For projects: `bambu project-repair *.3mf` (keeps a backup), then slice them again.
> `bambu info` warns about such files and `bambu print` refuses them.

### Fixed
- Presets now follow Bambu's `include` files. Without them every printer preset lost its start/end/filament-change/
  timelapse G-code, and about 1,800 filament presets (all but the A1 mini's) lost settings.
- Options given with a project (`slice project.3mf --set …`) dropped everything else saved in it. They are now
  applied on top. `--copies`, `--obj`, `--scale`, `--rotate…` and `--mirror` work on projects too.
- `--scale` with `--no-orient` left the model floating, or sunk into the bed with its bottom cut off.
- STEP files always failed (Bambu's headless engine can't open them). They are now converted first.
- `--printer` for anything but the default printer failed as "not compatible with the process preset"; process,
  filament and plate now default to ones made for the chosen printer. Full model names work.
- 104 print settings the app offers (brim type, wall order, jerk, ironing direction …) were rejected as unknown.
- Projects with empty plates couldn't be sliced; empty plates are skipped, as in the app.
- `--mirror` was ignored together with per-object settings; colours in a layout file shifted when one filament had
  none; filament grams counted only the first filament; `bracket-1.5mm.stl` became `bracket-1`.
- `project` replaced a project you had edited in the app; the previous one is now kept as `NAME.bak.3mf`.
- `project-set` changes could be undone when the project was opened in the app.
- `model-info` left a `result.json` next to your model.
- Plain `.3mf` models were treated as Bambu projects.
- Mistakes in options, missing files and network problems give one-line errors instead of tracebacks, and slicing
  errors give the engine's actual reason.
- `print` refuses files for another printer model or nozzle, plates that don't exist, a busy printer, and several
  filaments without an AMS mapping (all colours used to be sent to tray 1).
- The saved access code file is never readable by others, not even while it's written.

### Added
- **Projects:** `project-info`; `project-set` with position, rotation, scale, name, printable, colours, plate options,
  `--clone`, `--delete`, `--add-plate`, `--delete-plate`; `part-add` / `part-remove` (modifiers, negative parts,
  support blockers/enforcers, extra parts, text), `height-range`, `layer-height` (variable layer height),
  `layer-event` (pause, filament change, G-code at a height), `paint` (supports, seams, fuzzy skin, colours),
  `project-repair`.
- **Models:** `cut` (with alignment pegs), `boolean`, `text` (emboss/engrave), `split`, `simplify`, `shape`.
- **Sliced files:** `layers` (list layers or draw one), `export-gcode`; `slice --plate N`, `--arrange`, `--orient`,
  `--allow-rotations`; `total_time` including the printer's preparation.
- **Calibration prints:** `calibrate temp|flow|pa|speed|vfa`.
- **Printer:** `printer discover|default`, `ams list|load|unload|set|read|control`, `home`, `jog`, `extrude`, `fan`,
  `skip`, `option`, `calibrate-printer`, `clear-error`, `firmware`, `download`, `print-stored`, `print --ams-map`.
  Commands report whether the printer confirmed them.
- `--set key=@file` reads a value (e.g. G-code) from a file.

### Changed
- Editing a project copies unchanged geometry as is: seconds instead of minutes for large projects.
- `model-info --json` reports `fits` and `printer`; it checks the selected printer's bed instead of 180 × 180 × 180.
- New dependencies: manifold3d, numpy, fonttools, cascadio.

## [0.2.0] - 2026-11-30

Lessons from slicing a 3,907-piece LEGO Technic kit into 40 projects.

### Added
- Per-object filaments and print settings now work **with auto-orient and auto-arrange** (before, any `--obj`
  switched to fixed placement). The tool arranges, writes the options into the project, and with several colours
  arranges again so the prime tower gets room. Copies of a model share its options.
- `bambu project-set` — change global and per-object settings of a saved project without re-arranging it.
- `--json` output of `slice` reports `plates` and a `per_plate` breakdown; `project` reports `plates`.

### Fixed
- Prime-tower positions are set for every plate created by auto-arrange (extra plates used Bambu's default spot,
  which runs off the A1 mini bed).

### Docs
- "Using with AI agents" section in the README and an `AGENTS.md` guide for Claude Code, Codex and other
  terminal-based AI tools.

## [0.1.0] - 2026-11-30

First public release.

### Slicing (via the installed Bambu Studio)
- `slice` / `project` for STL, 3MF, STEP and OBJ with any printer, process and filament preset.
- `--set key=value` for any of ~480 settings; `settings` and `profiles` to look them up.
- Plate type, copies, scale, rotation (X/Y/Z), mirror, auto-orient/arrange.
- `info`, `preview`, `model-info`, `export-stl` (merged or separate).

### Per-object control
- Multi-colour: several filaments with colours and a filament per object.
- Per-object print settings, exact placement on the bed, multiple plates.
- `--merge`, `--skip` (objects in a 3MF project), and JSON `--layout` files.
- Automatic prime-tower placement in a free corner for multi-colour plates.

### Bambu Studio integration
- Shares projects and user presets with the desktop app (`open`, `preset save/list/show/delete`, `app`).
- Follows the app's current printer / filament / quality selection by default.
- Repairs CLI-exported projects so the app opens them cleanly (escaped XML, no locked per-object
  settings, preset values restored, object filaments and names fixed).

### Printer control (LAN mode) — untested on real hardware
- `printer add/list/remove`, `status`, `print`, `pause`, `resume`, `stop`, `light`, `speed`, `temp`,
  `gcode`, `upload`, `files`, `delete`, `snapshot`, `raw` over MQTT / FTPS / camera stream.

### Reliability
- Time limit for every engine run (`BAMBU_CLI_TIMEOUT`) and a debug mode (`BAMBU_CLI_DEBUG=1`).
- Prevents macOS's hidden "reopen windows?" alert from hanging headless runs.
