# 3dx-mcp: MCP server for 3DEXPERIENCE CATIA

An [MCP](https://modelcontextprotocol.io) server that lets any MCP-capable AI assistant (Claude, Cursor, VS Code Copilot, LM Studio, … with any model) inspect and model in a **running 3DEXPERIENCE CATIA session** on Windows through CATIA's COM automation API.

Tested against 3DEXPERIENCE **R2026x** (Part Design). What works and what does not on that version is documented in [FEATURE_MAP.md](FEATURE_MAP.md).

![bicycle built through the server](examples/bicycle_views.jpg)

*A bicycle built entirely through this server ([examples/bicycle.py](examples/bicycle.py)): one body per component, 1720 × 600 × 955 mm.*

## What it gives the assistant

**Safety first.** All COM calls run on one thread, and a stuck call (e.g. a dialog open in CATIA) makes later calls fail fast instead of piling up. Every modifying call returns a **change report**: tree, parameters, volume, area, COG and newly failed features, before and after. `checkpoint` / `rollback` undo a whole job (new features deleted, parameter values restored, volume verified). There's also a `--read-only` mode.

| Area | Tools |
|---|---|
| Session | `catia_status`, `windows`, `activate_window` |
| Platform | `platform_search` (find parts, products, 3D Shapes or drawings by title, id, owner or attribute; read-only), `platform_open` (load a hit into the session, so the tools work on any model; nothing on the platform changes) |
| Inspect | `describe_part`, `parameters`, `feature_info`, `sketch_info`, `topology` (classified faces/edges), `find`, `get_selection` (with face/edge geometry), `product_tree`, `product_info` |
| Products | `product_bom` (quantity per reference, mass each and total, implied density), `product_measure` (total and per-component volume, mass, COG in product coordinates), `product_box` (exact X/Y/Z box of the whole product), `connections` (engineering connections), `focus_part` (inspect one component of an open product with the read tools; editing a component needs it open on its own) |
| Measure | `measure` (inertia, principal axes, density), `bounding_box` (exact X/Y/Z), `distance` (clearance, crash-safe), `interference` (overlap volume), `section` (cross-section area) |
| Change | `set_parameters`, `update_part`, `tree_edit` (rename/inactivate/delete/hide/colour…), `study` (what-if table over parameter values) |
| Safety | `checkpoint`, `rollback`, `check_part` (health check) |
| Output | `screenshot` (named views or a multi-view sheet, cropped), `report` (Markdown report with views, mass, size, features, formulas), `drawing` (A3 2D drawing as SVG/PDF/PNG, see below) |
| Code | `execute_python` (with preloaded helpers), `run_vbscript`, `list_api` (real member names from the installed type libraries), `recipes` (tested snippets) |
| Start | `guide` (workflow and rules, for clients that do not show server instructions) |

### Self-checking modelling helpers (inside `execute_python`)

`sketch`, `pad`, `pocket`, `hole` (simple / counterbored / countersunk), `fillet`, `fillet_face`, `chamfer`, `shell`, `revolve`, `rib`, `sweep_cut`, `rect_pattern`, `circ_pattern`, `mirror`; surfaces `point`, `line`, `plane_offset`, `circle`, `extrude`, `revolve_surface`, `loft_surface`, `fill`, `join`, `close_surface`, `thick_surface`, `loft_solid`; profiles `rounded_rect`, `slot`; design intent `param`, `formula`, `param_rect`, `param_circle` (fully constrained sketches with named dimensions); picking `pick_face("Pad.1", "+z")`, `pick_edge(...)`.

Each modelling helper updates the part and checks that the volume moved the right way. If a pocket or pad cut or added nothing, it flips the direction and tries again. If the feature still fails, it **deletes the failed feature** and raises an error, so the part stays clean. Example:

```python
blk = pad(sketch("xy", polyline=[(0,0),(60,0),(60,40),(0,40)]), 20, name="Base")
top = pick_face("Base", "+z")
pocket(sketch(top, circles=[(10,10,4)]), 6)
hole(top, at=(40, 20, 20), diameter=6, depth=8, kind="counterbored", head_diameter=11, head_depth=4)
fillet_face("Base", "-z", 1)
```

## 2D drawings

CATIA's own drawing views cannot be linked to the 3D model through automation on this install (see [FEATURE_MAP.md](FEATURE_MAP.md)), so the `drawing` tool generates the drawing itself from the part's exact edges. It produces an A3 sheet as SVG (editable text), PDF and PNG, containing:

- front, top and left views (ISO first angle), at a scale chosen to fit;
- hidden edges dashed, cylinder outlines and fillet roundings, centre marks;
- overall and position dimensions;
- hole, counterbore, boss and slot callouts, corner and fillet radii;
- an iso picture and a title block.

Holes and solid material are told apart by the feature that made each face (Pad vs Hole/Pocket). The tool works best on prismatic, plate-like parts with holes along Z, so check each drawing before use.

```
drawing(title="Mounting plate", material="Aluminium 6082-T6")
```

![generated drawing](examples/drawing/mounting_plate.png)

## Requirements

- Windows, 3DEXPERIENCE with CATIA running and logged in (the server attaches to it; it never starts 3DEXPERIENCE).
- Python 3.10+ with `pip install -r requirements.txt` (`mcp` 2.3+, `pywin32`, `Pillow`, and `matplotlib` for the `drawing` tool).

## Setup: works with any MCP client and model

The server speaks plain MCP, so any app that supports MCP tools can use it, with whatever model that app runs (Claude, GPT, Gemini, local models). Below are the typical config formats; check your client's docs for the exact file location.

**Clients that start a local command (stdio):** Claude Code, Claude Desktop, Cursor, Windsurf, Cline, Continue, LM Studio, …

```json
{
  "mcpServers": {
    "catia": {
      "command": "C:\\path\\to\\python.exe",
      "args": ["C:\\path\\to\\3dx-mcp\\server.py"]
    }
  }
}
```

VS Code (Copilot agent mode) uses `.vscode/mcp.json` with a `servers` key instead:

```json
{ "servers": { "catia": { "type": "stdio", "command": "C:\\path\\to\\python.exe",
                          "args": ["C:\\path\\to\\3dx-mcp\\server.py"] } } }
```

**Clients that connect to a URL (HTTP):** start the server yourself, then point the client at the URL.

```
python server.py --http              # streamable HTTP: http://127.0.0.1:8765/mcp
python server.py --sse               # legacy SSE:       http://127.0.0.1:8765/sse
python server.py --http --port 9000  # other port
```

HTTP mode binds to `127.0.0.1` (this PC only). A non-local `--host` is refused in read-write mode unless you add `--allow-remote`, because `execute_python` can run any code on the PC. Web-only clients that need a public HTTPS URL (e.g. ChatGPT connectors) are not recommended for this server for the same reason.

Options:
- `--read-only` (or `CATIA_MCP_READ_ONLY=1`): only tools that do not change the model.
- `CATIA_TLB_DIR`: folder with CATIA's `*.tlb` files for `list_api`. By default it is found from the running session.

### Notes for non-Claude models

- Many clients do not show MCP server instructions to the model. Tell the model to **call `guide` first**: it returns the workflow, safety rules and tool overview.
- Tool schemas use plain types only (no `anyOf` unions), which keeps Gemini, OpenAI-compatible and local tool-calling stacks happy. Parameter values are text (`"45"`, `"12.5"`, `"25mm"`, `"30deg"`); numbers are accepted too.
- `screenshot` returns the image **and** a text line with the saved file path, for clients or models without image input.
- Small local models often struggle with long tool lists and multi-step CAD work. Use a model with solid tool calling, or start in `--read-only` mode to explore safely.
- `python tests/test_compat.py --http` checks the schemas and does a full round trip over HTTP with the generic MCP client.

## Tests

The tests run against the live session; nothing is saved to the platform. `tests/test_*.py` build their own geometry in a new, unsaved 3D Shape and compare every result with a hand-calculated value. Close those tabs without saving afterwards. `test_server.py` and `test_tools.py` expect the small bracket part they were written for.

```
python tests/test_modelling.py   # 15 checks
python tests/test_wide.py        # 30 checks
```

## Known limits (R2026x, this automation API)

- File export (STEP/STL/…), drafts, knowledge rules/checks/design tables: the calls fail. Use `report` and `screenshot` instead.
- Creating products and inserting components fail through the API, so assemblies can be read (`product_tree`, `product_measure`, `focus_part`) but not built. Tools that change the model refuse on a component inside a product (untested there). The bicycle example uses one body per component instead.
- `MeasurableBetween.DistanceMinTo(ref, None)` **crashes 3DEXPERIENCE**; the `distance` tool avoids it.
- Closing a tab from automation blocks on CATIA's save prompt.
- Nothing is saved to the 3DEXPERIENCE platform unless you save yourself.

See [FEATURE_MAP.md](FEATURE_MAP.md) for the full list of tested calls and traps.
