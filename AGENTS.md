# Using bambu-cli as an AI agent

Guide for AI coding agents (Claude Code, OpenAI Codex, Cursor, Gemini CLI, …) that operate Bambu Studio and
Bambu Lab printers for a user through the `bambu` command. Humans: see [README.md](README.md).

## Safety rules — always
1. **Never start a print, send G-code, stop a print or delete printer files without the user's explicit OK in
   this conversation.** `bambu print`, `stop`, `gcode`, `delete` and `raw` ask for confirmation; only pass `-y` /
   `--yes` after the user has said yes to that specific action. Remind them to check the bed is clear.
2. Before printing, tell the user the file, plate, estimated time and grams (`bambu --json info FILE`).
3. Don't overwrite the user's files: `bambu project X.3mf` writes `X-cli.3mf`; pass `--name` for new outputs.
4. Don't delete or edit the user's presets unless asked (`bambu preset delete` removes them from Bambu Studio too).
5. If a command fails, show the error; re-run with `BAMBU_CLI_DEBUG=1` to get the engine log, don't guess.

## Workflow that works
1. Inspect: `bambu model-info part.stl` (size, fits a 180×180×180 mm A1 mini bed?, watertight?).
2. Find settings: `bambu settings process <word>`, `bambu profiles filament <words> --printer "A1 mini"`.
3. Build: `bambu project … --open` so the user **sees it in Bambu Studio** and can adjust it.
4. After the user saves in the app: `bambu slice their-project.3mf` (keeps their settings and edits).
5. Report: `bambu --json info out.gcode.3mf`.
6. Print only after explicit approval: `bambu print out.gcode.3mf`.

## Large jobs (hundreds of parts)
- Put parts in a layout file with `copies`; keep each project to a few hundred pieces (Bambu's arrange slows down).
- One colour per project avoids AMS purge waste; give strength settings per object with `--obj` / layout `settings`.
- Supports turned on before arranging make Bambu spread parts much further apart; arrange first, then
  `bambu project-set P.3mf --set enable_support=1` if needed (watch for support collisions when slicing).

## Machine-readable output
Put `--json` **before** the command: `bambu --json slice part.stl`, `bambu --json info f.gcode.3mf`,
`bambu --json model-info part.stl`, `bambu --json app`, `bambu --json status`. Exit code is 0 on success,
non-zero with a one-line `error: …` on stderr otherwise.

`bambu --json slice` returns:
```json
{"file": "/abs/part.gcode.3mf", "preview": "/abs/part.png", "print_time": "14m 34s",
 "print_seconds": 874, "filament_g": 5.1, "plates": 1, "layers": 100, "per_plate": null,
 "profiles": {"printer": "...", "process": "...", "plate": "Textured PEI Plate", "filament": "..."}}
```
With several plates `layers` is null and `per_plate` lists `{plate, print_time, print_seconds, filament_g}`.
`bambu --json project` returns `{"project", "preview", "plates", "profiles"}`.

## Settings priority
explicit options (`--printer/--process/--filament/--set/--obj`) → settings saved in a `.3mf` project →
the printer/filament/quality currently selected in the Bambu Studio app → A1 mini defaults.
Use `--no-app-defaults` for reproducible results independent of the app.

## Key options (`slice` and `project`)
| Need | Option |
|---|---|
| Preset | `--printer "A1 mini 0.4"`, `--process "0.16mm Optimal"`, `--filament "PETG HF"` (fuzzy match) |
| Any setting | `--set key=value` (repeatable; find keys with `bambu settings`) |
| Build plate | `--plate-type textured\|smooth\|cool\|engineering\|supertack` |
| Copies / scale / rotate / mirror | `--copies N`, `--scale F`, `--rotate DEG` (Z), `--rotate-x`, `--rotate-y`, `--mirror x` |
| Multi-colour | `--filament A --filament B --color "#hex" --color "#hex" --obj 2:filament=2` |
| Per-object | `--obj "N:key=value;key=value"` — keys `filament`, `plate`, `x`, `y` (centre, mm), `mirror`, or any print setting |
| Whole job | `--layout job.json` (below) |
| Merge / skip | `--merge`; `bambu slice project.3mf --skip 2,3` |
| Change a saved project (no re-arrange) | `bambu project-set P.3mf --set k=v --obj "N:k=v"` (in place, or `-o out.3mf`) |
| Open in app | `--open` |

Per-object `filament` and print settings keep auto-orient/arrange (good for hundreds of parts); `x`, `y`, `plate`
switch to fixed placement.
Rules: objects are numbered in the order models are given (1-based). On a plate give x/y for every object or
none. Per-object options, mirror and X/Y rotation need STL/OBJ inputs.

## Layout file
```json
{
  "filaments": [{"preset": "PLA Basic", "color": "#FFFFFF"}, {"preset": "PLA Basic", "color": "#F72323"}],
  "objects": [
    {"model": "base.stl", "x": 60, "y": 90, "filament": 1},
    {"model": "logo.stl", "x": 120, "y": 90, "filament": 2, "settings": {"sparse_infill_density": "100%"}},
    {"model": "spare.stl", "plate": 2, "copies": 2}
  ]
}
```
Model paths are relative to the layout file. Keys per object: `model`, `copies`, `filament`, `plate`, `x`, `y`,
`mirror`, `settings`.

## What needs the app (tell the user)
Painting (supports, seams, colours), cut, text/emboss, boolean, modifier meshes, height-range modifiers and the
layer preview are app-only. Ask the user to do them in Bambu Studio and **File → Save**; then slice the saved `.3mf`.

## Printer (LAN mode)
`bambu printer add --ip IP --serial SERIAL --code ACCESS_CODE` once (values are on the printer's screen; needs
LAN Only + Developer Mode). Then `status [--watch]`, `pause`, `resume`, `light on|off`, `speed …`, `snapshot`.
Printer commands follow the community-documented protocol and are not yet verified on every model — if one fails,
report the error rather than retrying with different raw commands.
