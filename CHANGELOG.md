# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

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
