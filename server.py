"""MCP server for 3DEXPERIENCE CATIA (R2026x) via COM automation.

Attaches to an already running 3DEXPERIENCE session ("CATIA.Application" in the
Running Object Table). It never launches 3DEXPERIENCE itself, because that needs
the user's login.

All COM calls run on one dedicated thread (COM objects are apartment-bound).
A call that is still running in CATIA (for example blocked by a dialog) makes
later calls fail fast instead of queueing behind it. A call cancelled by the
client keeps running to completion in CATIA and is reported on the next call.

Read-only mode (set CATIA_MCP_READ_ONLY=1 or pass --read-only): only tools that
do not change the model are registered.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import math
import os
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pythoncom
import win32com.client
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from typing import Annotated
from pydantic import BeforeValidator


def _str_map(v):
    """Accept numbers/booleans from any client but publish a plain string schema."""
    return {str(k): (str(x).lower() if isinstance(x, bool) else str(x)) for k, x in v.items()} \
        if isinstance(v, dict) else v


def _str_list(v):
    return [str(x) for x in v] if isinstance(v, (list, tuple)) else v


StrMap = Annotated[dict[str, str], BeforeValidator(_str_map)]
StrList = Annotated[list[str], BeforeValidator(_str_list)]


def _num(s):
    """float for '45', '12.5', '-3' (CATIA's own parser uses the Windows decimal comma)."""
    try:
        return float(str(s).strip().replace(",", "."))
    except ValueError:
        return None

HERE = Path(__file__).resolve().parent
# Type libraries for list_api: CATIA_TLB_DIR, else found from the running session's CATDLLPath.
TLB_ENV = os.environ.get("CATIA_TLB_DIR", "")
PROGID = "CATIA.Application"
READ_ONLY = os.environ.get("CATIA_MCP_READ_ONLY", "").lower() in ("1", "true", "yes") or "--read-only" in sys.argv

# CATScriptLanguage / CatCaptureFormat values, read from InfTypeLib.tlb
LANG = {"vbscript": 0, "vba": 1, "basic": 2, "jscript": 4}
CAPTURE_JPEG = 5
SNAPSHOT_LIMIT = 2000  # max tree items / parameters read for a change report

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False)

_executor = ThreadPoolExecutor(max_workers=1, initializer=pythoncom.CoInitialize)
_state: dict = {"app": None, "globals": None, "inflight": None, "notes": [], "checkpoints": {}}


def _app():
    """Return a live CATIA.Application, reconnecting if the old proxy died."""
    app = _state["app"]
    if app is not None:
        try:
            app.Caption  # cheap liveness check
            return app
        except Exception:
            _state["app"] = None
    try:
        app = win32com.client.GetActiveObject(PROGID)
    except pythoncom.com_error as e:
        raise ToolError(
            "No running 3DEXPERIENCE session found. Start 3DEXPERIENCE, log in, "
            "open a CATIA app, then try again."
        ) from e
    _state["app"] = app
    _state["globals"] = None
    return app


def _com_msg(e: BaseException) -> str:
    a = getattr(e, "args", ())
    if len(a) > 2 and isinstance(a[2], tuple) and len(a[2]) > 2 and a[2][2]:
        return f"{a[2][1]}: {a[2][2]}".strip()
    return f"{type(e).__name__}: {e}"


async def _run(label: str, fn, *args):
    """Run fn on the COM thread; fail fast if a previous call is still running."""
    inflight = _state["inflight"]
    if inflight is not None and not inflight[2].done():
        name, started, _ = inflight
        raise ToolError(
            f"CATIA is still busy with '{name}' (started {time.time() - started:.0f}s ago). "
            "Most likely a dialog is open in CATIA or a long update is running. "
            "Check the CATIA window. Do not repeat a modifying call: it may still complete."
        )
    fut = asyncio.get_running_loop().run_in_executor(_executor, fn, *args)
    _state["inflight"] = (label, time.time(), fut)
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        def _done(f, label=label):
            exc = f.exception()
            _state["notes"].append(
                f"NOTE: the cancelled call '{label}' kept running in CATIA and "
                + ("finished without error." if exc is None else f"then failed: {_com_msg(exc)}")
                + " Check the model before repeating it."
            )
        fut.add_done_callback(_done)
        raise
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(_com_msg(e)) from e


def _notes() -> str:
    n, _state["notes"] = _state["notes"], []
    return ("\n".join(n) + "\n\n") if n else ""


def _safe(fn, default="?"):
    try:
        v = fn()
        return default if v is None else v
    except Exception:
        return default


def _typename(o) -> str:
    try:
        return o._oleobj_.GetTypeInfo().GetDocumentation(-1)[0]
    except Exception:
        return "?"


def _tab_part():
    """The active tab's Part, or None when the active object is not a Part."""
    obj = _safe(lambda: _app().ActiveEditor.ActiveObject, None)
    if obj is None or _safe(lambda: obj.MainBody, None) is None:
        return None
    return obj


def _focus_part():
    """Part of the component chosen with focus_part, while its product tab is active."""
    f = _state.get("focus")
    if not f:
        return None
    app = _app()
    root = _safe(lambda: app.ActiveEditor.GetService("PLMProductService").RootOccurrence.Name, None)
    if root != f["root"] or _safe(lambda: app.ActiveWindow.Caption, None) != f["window"]:
        return None
    return _safe(lambda: _part_at(f["path"])[0], None)


def _active_part():
    """The active Part: the tab's own Part, else the focused component of the active product."""
    part = _tab_part()
    return part if part is not None else _focus_part()


def _need_part(write: bool = False):
    part = _tab_part()
    if part is not None:
        return part
    part = _focus_part()
    if part is not None:
        if write:
            raise ToolError(
                f"The target is component [{_state['focus']['path']}] of a product (focus_part). "
                "Tools that change the model are not offered inside a product yet (untested). "
                "Open the part on its own to edit it: platform_open(id='<its 3sh- id>') "
                "(focus_part shows the id), then work in that tab.")
        return part
    if _safe(lambda: _app().ActiveEditor.GetService("PLMProductService").RootOccurrence, None) is not None \
            and _safe(lambda: _app().ActiveEditor.ActiveObject.MainBody, None) is None:
        raise ToolError("The active tab is a product, not a Part. Use product_tree, then "
                        "focus_part('<path>') to inspect one component with the part tools, or "
                        "product_measure for assembly mass/COG.")
    raise ToolError("The active object is not a Part. Open a 3D Shape in Part Design "
                    "(platform_search / platform_open can load one).")


def _short(full: str) -> str:
    """Parameter name without the leading part name."""
    return full.split("\\", 1)[-1]


_MODE = (
    "READ-ONLY MODE: tools that change the model are disabled. " if READ_ONLY else ""
)

mcp = MCPServer(
    name="catia",
    instructions=(
        _MODE
        + "Controls a running 3DEXPERIENCE CATIA session through its COM automation API "
        "(same object model as CATIA V5 automation, plus 3DEXPERIENCE editors/PLM services). "
        "Start with catia_status, then describe_part for the tree, volume and update state. "
        "Dedicated tools (prefer them over code): parameters / set_parameters (read and drive "
        "dimensions by name), update_part (recompute, list and optionally delete failed "
        "features), checkpoint / rollback (undo everything done since a checkpoint: new "
        "features deleted, parameter values restored), measure (inertia, principal axes, box), "
        "bounding_box (exact X/Y/Z extents), topology (classified faces/edges of a feature: "
        "use before any fillet/chamfer/shell/hole/sketch-on-face), sketch_info (sketch axis, "
        "geometry coordinates, constraint status), feature_info (how a feature is defined: "
        "sketch, limits, direction, diameter/radius, parameters), check_part (health check: "
        "failed features, broken sketches, dead formulas, loose/empty bodies; run it after a "
        "modelling job), windows / activate_window (list and switch CATIA tabs; tools work on "
        "the active tab), product_tree / product_info (assembly "
        "structure, PLM attributes, component positions), product_measure (assembly and "
        "per-component volume/mass/COG in product coordinates), focus_part (point the read "
        "tools - describe_part, parameters, measure, topology, feature_info, sketch_info, "
        "bounding_box - at one component of the open product, in the part's own coordinates; "
        "modifying tools refuse there: open the part on its own to edit), product_bom "
        "(quantities per reference, mass each/total, implied density), product_box (exact X/Y/Z "
        "box of the whole product), connections (engineering connections / assembly "
        "constraints of the product), "
        "platform_search / platform_open (find objects on the 3DEXPERIENCE platform by title, "
        "id, owner or attribute and open one in the session: the way to work on any part or "
        "product, not only the one already open; opening changes nothing on the platform), "
        "find (search the tree, optionally highlight in CATIA), screenshot (named views or a "
        "multi-view sheet), recipes (tested code snippets: call it before writing feature code). "
        "Take a checkpoint before any multi-step modelling job. For modelling use the "
        "self-checking helpers in execute_python (sketch, pad, pocket, hole incl. counterbored/"
        "countersunk, fillet, fillet_face, chamfer, rect_pattern, circ_pattern, mirror, revolve, "
        "shell, rib, sweep_cut; recipes('modelling')): they verify "
        "the volume change, fix pocket/pad direction and delete failed features themselves. "
        "For driven dimensions use param()/formula() and fully constrained param_rect()/"
        "param_circle() sketches with named dims (recipes('design_intent')); rounded "
        "profiles recipes('profiles'); wireframe/surfaces/close-to-solid recipes('surfaces'). "
        "Other tools: study (what-if table over parameter values, original restored), "
        "interference (overlap volume of two bodies), distance (clearance between two "
        "elements, with closest points), section (cross-section area and outline "
        "at a plane), tree_edit (rename/inactivate/activate/"
        "delete/hide/show/color/opacity by name), measure(density=) for mass of a given "
        "material, report (Markdown report with views, mass, size, features, formulas, health "
        "check), drawing (A3 2D drawing generated from the exact edges: views, hidden lines, "
        "dimensions, hole/slot callouts, title block; use it and report instead of CATIA drawings/export, "
        "which cannot be driven from automation here). "
        "Hidden bodies do not count in part volume/mass. "
        "Use execute_python for everything else; `catia` is the Application, and helpers "
        "part, ed, sel, sf, hsf, ref(), faces(), edges(), vol(), find(), delete(), "
        "rect_sketch() are preloaded (see recipes('helpers')). "
        "Its reply ends with a change report (tree, parameters, volume, area, COG, newly "
        "failed features): read it. "
        "Work in the loop inspect -> change -> part.Update() -> verify (volume, COG, area). "
        "Classify each change as PASS, NO_EFFECT (nothing changed), WRONG_EFFECT or "
        "INCONCLUSIVE, and never silently repeat a modifying call that errored or was "
        "cancelled: check the model first. "
        "Use list_api to check real interface member names from the installed type "
        "libraries before guessing. "
        "3DEXPERIENCE specifics (tested R2026x): in Part Design, catia.ActiveEditor.ActiveObject "
        "IS the Part (no GetItem('Part')). V5's SPAWorkbench/Measurable do not exist; use "
        "catia.ActiveEditor.GetService('InertiaService').GetInertiaElement(part) for "
        "volume/area/mass/COG (SI units: m, m2, m3, kg) and "
        "GetService('MeasurableService') for geometric measures. Output (ByRef) arguments "
        "come back from Python as a returned tuple, e.g. inertia.GetCOGPosition(), but "
        "array outputs (e.g. Sketch.GetAbsoluteAxisData) come back unfilled: use "
        "run_vbscript for those. Sketch axes: PlaneXY H=X,V=Y; PlaneYZ H=Y,V=Z; "
        "PlaneZX H=Z,V=X. Face/edge references for fillet, chamfer, shell, hole: "
        "faces(feature) / edges(feature) in execute_python. "
        "Pockets/holes sketched on a face plane can succeed and cut "
        "nothing (set DirectionOrientation, Reverse() or IsSymmetric). A failed feature "
        "stays in the tree and breaks part.Update(): delete it at once "
        "(update_part(delete_failed=True)). MeasurableService "
        "returns areas in m2 but radii in mm. "
        "CRASHES 3DEXPERIENCE: MeasurableBetween.DistanceMinTo(ref, None) - never pass None "
        "to an array argument; for clearances use the distance tool (built on the safe "
        "DistanceMinToPoint). "
        "Known NOT to work (R2026x): ActiveDocument, ExportData (any format), AddNewDraft, "
        "knowledge checks/rules/design tables, Evaluate with CATPython. Never call dialogs "
        "(MsgBox, InputBox, FileSelectionBox, StartCommand) and never Window.Close() (save "
        "prompt): they block the session. Full map: "
        f"{(HERE / 'FEATURE_MAP.md').as_posix()}. Changes in CATIA "
        "are not saved to the 3DEXPERIENCE platform unless you save explicitly; ask before saving."
    ),
)


def _tool(annotations: ToolAnnotations):
    """Register a tool unless it changes the model and the server is read-only."""
    def deco(fn):
        if not (READ_ONLY and not annotations.read_only_hint):
            mcp.tool(annotations=annotations)(fn)
        return fn
    return deco


# ---------------------------------------------------------------- status
def _status() -> str:
    app = _app()
    lines = [
        f"Mode: {'read-only' if READ_ONLY else 'read-write'}",
        f"Caption: {_safe(lambda: app.Caption)}",
        f"Visible: {_safe(lambda: app.Visible)}",
        f"Workbench: {_safe(lambda: app.GetWorkbenchId())}",
    ]
    ed = _safe(lambda: app.ActiveEditor, None)
    if ed is not None:
        lines.append(f"ActiveEditor: {_safe(lambda: ed.Name)}")
        obj = _safe(lambda: ed.ActiveObject, None)
        if obj is not None:
            lines.append(f"ActiveObject: {_safe(lambda: obj.Name)} ({_typename(obj)})")
        sel = _safe(lambda: ed.Selection, None)
        if sel is not None:
            lines.append(f"Selection count: {_safe(lambda: sel.Count)}")
    else:
        lines.append("ActiveEditor: none (no object open?)")
    eds = _safe(lambda: app.Editors, None)
    if eds is not None:
        n = _safe(lambda: eds.Count, 0)
        lines.append(f"Editors open: {n}")
        for i in range(1, int(n) + 1):
            lines.append(f"  {i}: {_safe(lambda: eds.Item(i).Name)}")
    wins = _safe(lambda: app.Windows, None)
    if wins is not None:
        n = _safe(lambda: wins.Count, 0)
        lines.append(f"Windows: {n}")
        for i in range(1, int(n) + 1):
            lines.append(f"  {i}: {_safe(lambda: wins.Item(i).Caption)}")
    cps = _state["checkpoints"]
    lines.append(f"Checkpoints: {', '.join(cps) if cps else 'none'}")
    return "\n".join(lines)


@_tool(READ)
async def catia_status() -> str:
    """Connect to the running 3DEXPERIENCE session and report mode, app, editors, windows,
    selection and the checkpoints held by this server."""
    return _notes() + await _run("catia_status", _status)


# ---------------------------------------------------------------- tree walking
def _walk_sets(container, prefix, out, limit):
    hbs = _safe(lambda: container.HybridBodies, None)
    if hbs is None:
        return
    for i in range(1, hbs.Count + 1):
        h = hbs.Item(i)
        out.append((f"set {prefix}{h.Name}", h, "set"))
        hs = h.HybridShapes
        for j in range(1, hs.Count + 1):
            if len(out) > limit:
                raise OverflowError
            s = hs.Item(j)
            out.append((f"{prefix}{h.Name}/{s.Name}", s, "gsd"))
        sk = _safe(lambda: h.HybridSketches, None)
        if sk is not None:
            for j in range(1, sk.Count + 1):
                s = sk.Item(j)
                out.append((f"{prefix}{h.Name}/{s.Name}", s, "sketch"))
        _walk_sets(h, f"{prefix}{h.Name}/", out, limit)


def _walk(part, limit=SNAPSHOT_LIMIT):
    """(key, object, kind) for every body, sketch, feature, set, GSD element,
    user parameter and relation of the part, in tree order. Raises OverflowError past limit."""
    out = []
    for i in range(1, part.Bodies.Count + 1):
        b = part.Bodies.Item(i)
        out.append((f"body {b.Name}", b, "body"))
        for coll, kind in ((b.Sketches, "sketch"), (b.Shapes, "shape")):
            for j in range(1, coll.Count + 1):
                if len(out) > limit:
                    raise OverflowError
                o = coll.Item(j)
                out.append((f"{b.Name}/{o.Name}", o, kind))
        _walk_sets(b, f"{b.Name}/", out, limit)
    _walk_sets(part, "", out, limit)
    rel = part.Relations
    for i in range(1, rel.Count + 1):
        r = rel.Item(i)
        out.append((f"rel {r.Name}", r, "rel"))
    ps = part.Parameters
    if ps.Count <= limit:
        for i in range(1, ps.Count + 1):
            p = ps.Item(i)
            if _short(p.Name).count("\\") == 0:
                out.append((f"param {_short(p.Name)}", p, "param"))
    return out


def _broken(part, items):
    return [k for k, o, kind in items
            if kind in ("shape", "gsd") and _safe(lambda o=o: part.IsUpToDate(o), True) is False]


# ---------------------------------------------------------------- part inspection
def _inertia(obj):
    ie = _app().ActiveEditor.GetService("InertiaService").GetInertiaElement(obj)
    return {
        "volume_mm3": round(ie.GetVolume() * 1e9, 3),
        "area_mm2": round(ie.GetArea() * 1e6, 3),
        "mass_kg": round(ie.GetMass(), 4),
        "cog_mm": [round(c * 1000, 3) for c in ie.GetCOGPosition()],
    }


def _user_params(part, limit=SNAPSHOT_LIMIT):
    """Parameters directly under the part (Part\\Name), not feature-internal ones."""
    ps = part.Parameters
    n = int(ps.Count)
    if n > limit:
        return None
    out = {}
    for i in range(1, n + 1):
        p = ps.Item(i)
        full = p.Name
        if full.count("\\") == 1:
            out[full.split("\\")[-1]] = _safe(lambda: p.ValueAsString())
    return out


def _describe() -> str:
    part = _need_part()
    lines = [f"Part: {part.Name}  (in work: {_safe(lambda: part.InWorkObject.Name)})"]
    broken = []
    for i in range(1, part.Bodies.Count + 1):
        b = part.Bodies.Item(i)
        lines.append(f"Body {b.Name}{' (main)' if b.Name == part.MainBody.Name else ''}:")
        sk = b.Sketches
        for j in range(1, sk.Count + 1):
            lines.append(f"  sketch {sk.Item(j).Name}")
        for j in range(1, b.Shapes.Count + 1):
            s = b.Shapes.Item(j)
            flags = []
            if _safe(lambda: part.IsInactive(s), False):
                flags.append("INACTIVE")
            if _safe(lambda: part.IsUpToDate(s), True) is False:
                flags.append("NOT UP TO DATE")
                broken.append(s.Name)
            lines.append(f"  {_typename(s):22} {s.Name} {' '.join(flags)}".rstrip())
    for i in range(1, part.HybridBodies.Count + 1):
        h = part.HybridBodies.Item(i)
        hs = h.HybridShapes
        lines.append(f"Geometrical set {h.Name}: {hs.Count} elements")
        for j in range(1, min(hs.Count, 50) + 1):
            s = hs.Item(j)
            lines.append(f"  {_typename(s):22} {s.Name}")
        if hs.Count > 50:
            lines.append(f"  ... {hs.Count - 50} more")
    up = _user_params(part)
    lines.append(f"User parameters: {up if up is not None else 'too many to list'}")
    rel = part.Relations
    lines.append(f"Relations: {[rel.Item(i).Name for i in range(1, rel.Count + 1)]}")
    try:
        lines.append(f"Inertia: {_inertia(part)}")
    except Exception as e:
        lines.append(f"Inertia: unavailable ({_com_msg(e)})")
    lines.append(f"Features not up to date: {broken or 'none'}")
    return "\n".join(lines)


@_tool(READ)
async def describe_part() -> str:
    """Read-only overview of the active Part: bodies, features (type, inactive / not up to
    date), sketches, geometrical sets, user parameters, relations, volume/area/mass/COG."""
    return _notes() + await _run("describe_part", _describe)


# ---------------------------------------------------------------- change report
def _snapshot():
    part = _active_part()
    if part is None:
        return None
    snap = {"tree": None, "params": None, "inertia": None, "broken": None}
    try:
        items = _walk(part)
        snap["tree"] = [k for k, _, kind in items if kind != "param"]
        snap["broken"] = _broken(part, items)
    except Exception:
        pass
    try:
        ps = part.Parameters
        if ps.Count <= SNAPSHOT_LIMIT:
            snap["params"] = {ps.Item(i).Name: _safe(lambda i=i: ps.Item(i).ValueAsString())
                              for i in range(1, ps.Count + 1)}
    except Exception:
        pass
    try:
        snap["inertia"] = _inertia(part)
    except Exception:
        pass
    return snap


def _change_report(before, after) -> str:
    if before is None or after is None:
        return "change report: not available (active object is not a Part)"
    lines, changed, unknown = [], False, False
    if before["tree"] is None or after["tree"] is None:
        unknown = True
        lines.append("tree: too large / unreadable, not compared")
    else:
        bset, aset = set(before["tree"]), set(after["tree"])
        added = [x for x in after["tree"] if x not in bset]
        removed = [x for x in before["tree"] if x not in aset]
        if added or removed:
            changed = True
            if added:
                lines.append(f"tree added: {added[:20]}{' ...' if len(added) > 20 else ''}")
            if removed:
                lines.append(f"tree removed: {removed[:20]}{' ...' if len(removed) > 20 else ''}")
        else:
            lines.append("tree: unchanged")
    if before["params"] is None or after["params"] is None:
        unknown = True
        lines.append("parameters: not compared")
    else:
        diff = {k: (before["params"].get(k), v) for k, v in after["params"].items()
                if k in before["params"] and before["params"][k] != v}
        new = [k for k in after["params"] if k not in before["params"]]
        gone = [k for k in before["params"] if k not in after["params"]]
        if diff:
            changed = True
            items = [f"{_short(k)}: {a} -> {b}" for k, (a, b) in list(diff.items())[:15]]
            lines.append(f"parameters changed ({len(diff)}): {items}")
        if new or gone:
            changed = True
            lines.append(f"parameters: {len(new)} new, {len(gone)} removed")
        if not (diff or new or gone):
            lines.append("parameters: unchanged")
    bi, ai = before["inertia"], after["inertia"]
    if bi is None or ai is None:
        unknown = True
        lines.append(f"volume: {bi and bi['volume_mm3']} -> {ai and ai['volume_mm3']} mm3 (could not compare)")
    else:
        if bi["volume_mm3"] != ai["volume_mm3"]:
            changed = True
            dv = ai["volume_mm3"] - bi["volume_mm3"]
            lines.append(f"volume: {bi['volume_mm3']} -> {ai['volume_mm3']} mm3 ({dv:+.3f})")
        else:
            lines.append(f"volume: unchanged ({ai['volume_mm3']} mm3)")
        if bi["area_mm2"] != ai["area_mm2"]:
            changed = True
            lines.append(f"area: {bi['area_mm2']} -> {ai['area_mm2']} mm2")
        shift = math.dist(bi["cog_mm"], ai["cog_mm"])
        if shift > 1e-3:
            changed = True
            lines.append(f"COG: {bi['cog_mm']} -> {ai['cog_mm']} mm (moved {shift:.3f})")
    if after["broken"]:
        newly = [k for k in after["broken"] if k not in (before["broken"] or [])]
        lines.append(f"FAILED / NOT UP TO DATE: {after['broken']}"
                     + (f" (new: {newly})" if newly else "")
                     + " -> fix or update_part(delete_failed=True)")
    verdict = "yes" if changed else ("unknown" if unknown else "no")
    return f"--- change report: modified={verdict} ---\n" + "\n".join(lines)


def _reported(fn, *args):
    """Run fn(*args) on the COM thread with a before/after change report."""
    before = _snapshot()
    try:
        out = fn(*args)
    except ToolError as e:
        raise ToolError(f"{e}\n\n{_change_report(before, _snapshot())}") from e
    except Exception as e:
        raise ToolError(f"{_com_msg(e)}\n\n{_change_report(before, _snapshot())}") from e
    return f"{out}\n\n{_change_report(before, _snapshot())}".strip()


# ---------------------------------------------------------------- python
HELPERS = r'''
import math
ed = catia.ActiveEditor
part = ed.ActiveObject
sel = ed.Selection
try:
    sf, hsf, oe = part.ShapeFactory, part.HybridShapeFactory, part.OriginElements
except Exception:
    sf = hsf = oe = None

def ref(o):
    """Reference to an object (for sketches on planes, GSD inputs, ...)."""
    return part.CreateReferenceFromObject(o)

def find(name):
    """Any tree object by name (feature, sketch, body, set, GSD element)."""
    return part.FindObjectByName(name)

def _topo(obj, kind):
    if isinstance(obj, str):
        obj = find(obj)
    sel.Clear(); sel.Add(obj); sel.Search(f"Topology.{kind},sel")
    out = [sel.Item(i).Reference for i in range(1, sel.Count + 1)]
    sel.Clear()
    return out

def faces(obj):
    """Face references of a feature/body (for fillet, shell, hole, sketch support)."""
    return _topo(obj, "Face")

def edges(obj):
    """Edge references of a feature/body (for fillet, chamfer)."""
    return _topo(obj, "Edge")

def vol(o=None):
    """Volume in mm3 of the part (default) or of a body; 0.0 when there is no solid yet."""
    try:
        return round(ed.GetService("InertiaService").GetInertiaElement(o if o is not None else part).GetVolume() * 1e9, 3)
    except Exception:
        return 0.0

def delete(*objs):
    """Delete objects (or names) from the tree."""
    sel.Clear()
    for o in objs:
        sel.Add(find(o) if isinstance(o, str) else o)
    sel.Delete(); sel.Clear()

def work_body():
    """The body features go into: the in-work object if it is a body, else the body that
    contains the in-work feature, else the main body."""
    iw = part.InWorkObject
    for o in (iw, getattr(getattr(iw, "Parent", None), "Parent", None)):
        try:
            o.Sketches
            return o
        except Exception:
            pass
    return part.MainBody

_PLANES = {"xy": "PlaneXY", "yz": "PlaneYZ", "zx": "PlaneZX"}

def _support(s):
    """'xy'/'yz'/'zx' -> origin plane; any other name -> reference of that tree element
    (e.g. a plane made with plane_offset); objects/references pass through."""
    if isinstance(s, str):
        if s.lower() in _PLANES:
            return getattr(oe, _PLANES[s.lower()])
        return part.CreateReferenceFromObject(find(s))
    return s

def rect_sketch(support, x0, y0, w, h, body=None, name=None):
    """Closed rectangle sketch on a plane ('xy'/'yz'/'zx', plane or face reference)."""
    return sketch(support, polyline=[(x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)],
                  body=body, name=name)

def sketch(support, polyline=None, closed=True, circles=(), points=(), lines=(), arcs=(),
           body=None, name=None):
    """Sketch on 'xy'/'yz'/'zx', a plane or a face reference (pick_face). Coordinates are
    sketch H,V (sketch_info shows where they land in 3D).
    polyline [(h,v),...] (closed unless closed=False), circles [(h,v,r)], points [(h,v)]
    (hole centres), lines [(h1,v1,h2,v2)], arcs [(h,v,r,start_deg,end_deg)] counter-
    clockwise. Profiles: sketch("xy", **rounded_rect(0,0,40,20,5)), **slot(...)."""
    b = body or work_body()
    s = b.Sketches.Add(_support(support))
    if name:
        s.Name = name
    f = s.OpenEdition()
    if polyline:
        p = list(polyline)
        segs = zip(p, p[1:] + p[:1]) if closed else zip(p, p[1:])
        for (a, c), (d, e) in segs:
            f.CreateLine(a, c, d, e)
    for h_, v_, r_ in circles:
        f.CreateClosedCircle(h_, v_, r_)
    for h_, v_ in points:
        f.CreatePoint(h_, v_)
    for a, c, d, e in lines:
        f.CreateLine(a, c, d, e)
    for h_, v_, r_, a0, a1 in arcs:
        f.CreateCircle(h_, v_, r_, math.radians(a0), math.radians(a1))
    s.CloseEdition()
    part.UpdateObject(s)
    return s

def _try_update(feat):
    try:
        part.UpdateObject(feat)
        return None
    except Exception as e:
        return e

def _settle(feat, label, v0, want, variants):
    """Update feat; apply variants (callables) until the volume moves the wanted way
    ('+', '-' or 'any'). On failure delete feat, update, raise. Returns feat."""
    errors = []
    for i, change in enumerate(variants):
        if change is not None:
            change()
        e = _try_update(feat)
        if e is not None:
            errors.append(f"try {i + 1}: {e}")
            continue
        dv = vol() - v0
        ok = dv > 1e-6 if want == "+" else dv < -1e-6 if want == "-" else abs(dv) > 1e-6
        if ok:
            try:
                part.Update()   # leave the whole part up to date, so measuring tools work
            except Exception as e:
                print(f"note: part.Update() after {label} failed: {e}")
            print(f"{label} {feat.Name}: volume {dv:+.3f} mm3 (try {i + 1})")
            return feat
        errors.append(f"try {i + 1}: no effect (volume {dv:+.3f})")
    try:
        errors.append(f"its sketch {feat.Sketch.Name} was kept (reuse or delete it)")
    except Exception:
        pass
    delete(feat)
    try:
        part.Update()
    except Exception:
        pass
    raise RuntimeError(f"{label} failed and was deleted: " + "; ".join(errors))

def _flip(feat):
    def f():
        feat.DirectionOrientation = 1 - int(feat.DirectionOrientation)
    return f

def pad(sk, length, second=0.0, symmetric=False, name=None):
    """Pad that must ADD material; flips direction if the first try adds nothing."""
    v0 = vol()
    p = sf.AddNewPad(sk, float(length))
    if name:
        p.Name = name
    if second:
        p.SecondLimit.Dimension.Value = float(second)
    if symmetric:
        p.IsSymmetric = True
    return _settle(p, "pad", v0, "+", [None, _flip(p)])

def pocket(sk, depth=10.0, through=False, symmetric=False, name=None):
    """Pocket that must REMOVE material; flips direction if the first try cuts nothing.
    through=True cuts up to the last face (through all)."""
    v0 = vol()
    pk = sf.AddNewPocket(sk, float(depth))
    if name:
        pk.Name = name
    if through:
        pk.FirstLimit.LimitMode = 2
    if symmetric:
        pk.IsSymmetric = True
    return _settle(pk, "pocket", v0, "-", [None, _flip(pk)])

def hole(face, at, diameter, depth=10.0, through=False, v_bottom=False, name=None,
         kind="simple", head_diameter=None, head_depth=None, head_angle=90.0):
    """Hole into `face` (Reference, e.g. pick_face(...)) at world point `at` (x, y, z, on
    the face). kind 'simple', 'counterbored' (head_diameter, head_depth) or 'countersunk'
    (head_diameter, head_angle). Must remove material; reverses if the first try cuts nothing."""
    v0 = vol()
    x, y, z = at
    h = sf.AddNewHoleFromPoint(float(x), float(y), float(z), face, float(depth))
    h.Diameter.Value = float(diameter)
    if name:
        h.Name = name
    h.BottomType = 1 if v_bottom else 0
    if through:
        h.BottomLimit.LimitMode = 2
    if kind == "counterbored":
        h.Type = 2
        h.HeadDiameter.Value = float(head_diameter)
        h.HeadDepth.Value = float(head_depth)
    elif kind == "countersunk":
        h.Type = 3
        h.CounterSunkMode = 2          # angle + diameter
        h.HeadAngle.Value = float(head_angle)
        h.HeadDiameter.Value = float(head_diameter)
    elif kind != "simple":
        raise ValueError("kind must be simple, counterbored or countersunk")
    return _settle(h, "hole", v0, "-", [None, h.Reverse])

def rib(profile_sketch, path, name=None):
    """Sweep a closed profile sketch along a path (sketch/curve) and ADD material.
    The profile should sit on a plane through the path's start (e.g. plane_offset)."""
    v0 = vol()
    r = sf.AddNewRib(find(profile_sketch) if isinstance(profile_sketch, str) else profile_sketch,
                     find(path) if isinstance(path, str) else path)
    if name:
        r.Name = name
    return _settle(r, "rib", v0, "+", [None])

def sweep_cut(profile_sketch, path, name=None):
    """Sweep a closed profile along a path and REMOVE material (CATIA 'Slot')."""
    v0 = vol()
    s = sf.AddNewSlot(find(profile_sketch) if isinstance(profile_sketch, str) else profile_sketch,
                      find(path) if isinstance(path, str) else path)
    if name:
        s.Name = name
    return _settle(s, "sweep_cut", v0, "-", [None])

def fillet_face(target, side, radius, name=None):
    """Fillet every edge of the planar face of `target` facing `side` ('+z' etc.), e.g. round
    a top rim (hole rims on that face included). CATIA refuses a face as fillet input, so
    the edges lying in that face's plane are collected and filleted together."""
    d = _DIRS[side.lower()] if isinstance(side, str) else tuple(side)
    refs, data = _topo_data(part, target, "faces")
    planes = [x for x in data if x["type"] == "plane" and abs(sum(a * b for a, b in zip(x["normal"], d))) > 0.999]
    if not planes:
        raise ValueError(f"no planar face of {target} facing {side}")
    face = max(planes, key=lambda x: sum(a * b for a, b in zip(x["center"], d)))
    level = sum(a * b for a, b in zip(face["center"], d))
    erefs, edata = _topo_data(part, target, "edges")
    picked = []
    for r_, e in zip(erefs, edata):
        pos = e.get("mid") or e.get("center")
        if pos is None:
            continue
        flat = e["type"] != "line" or abs(sum(a * b for a, b in zip(e["direction"], d))) < 1e-6
        if flat and abs(sum(a * b for a, b in zip(pos, d)) - level) < 1e-4:
            picked.append(r_)
    if not picked:
        raise ValueError(f"no edges found on the {side} face of {target}")
    print(f"fillet_face: {len(picked)} edges on the {side} face of {target}")
    return fillet(picked, radius, name=name)

def fillet(edge_refs, radius, name=None):
    """Constant-radius fillet on one or more edge References (pick_edge / edges())."""
    es = edge_refs if isinstance(edge_refs, (list, tuple)) else [edge_refs]
    v0 = vol()
    f = sf.AddNewSolidEdgeFilletWithConstantRadius(es[0], 1, float(radius))
    for e in es[1:]:
        f.AddObjectToFillet(e)
    if name:
        f.Name = name
    return _settle(f, "fillet", v0, "any", [None])

_DIRS = {"+x": (1, 0, 0), "-x": (-1, 0, 0), "+y": (0, 1, 0), "-y": (0, -1, 0),
         "+z": (0, 0, 1), "-z": (0, 0, -1)}

def construction_set():
    """Hidden geometrical set MCP_Construction for helper axes (created once)."""
    iw = part.InWorkObject
    try:
        hb = part.HybridBodies.Item("MCP_Construction")
    except Exception:
        hb = part.HybridBodies.Add()
        hb.Name = "MCP_Construction"
        sel.Clear(); sel.Add(hb); sel.VisProperties.SetShow(1); sel.Clear()
    try:
        part.InWorkObject = iw
    except Exception:
        pass
    return hb

def axis_line(direction, through=(0, 0, 0)):
    """Construction line through a point along '+x'..'-z' or a vector (for patterns, axes)."""
    d = _DIRS[direction.lower()] if isinstance(direction, str) else tuple(direction)
    hb = construction_set()
    p = hsf.AddNewPointCoord(*[float(c) for c in through]); hb.AppendHybridShape(p)
    ln = hsf.AddNewLinePtDir(p, hsf.AddNewDirectionByCoord(*[float(c) for c in d]), 0, 10, False)
    hb.AppendHybridShape(ln)
    part.UpdateObject(ln)
    return ln

def _in_body_of(feat):
    try:
        part.InWorkObject = feat.Parent.Parent
    except Exception:
        pass

def rect_pattern(feature, n1, step1, dir1="+x", n2=1, step2=10.0, dir2="+y", name=None):
    """Rectangular pattern of a feature (object or name): n1 copies every step1 along dir1
    ('+x'..'-z' or vector), n2 along dir2. Must change the volume."""
    f = find(feature) if isinstance(feature, str) else feature
    l1, l2 = axis_line(dir1), axis_line(dir2)
    _in_body_of(f)
    v0 = vol()
    rp = sf.AddNewRectPattern(f, int(n1), int(n2), float(step1), float(step2), 1, 1,
                              ref(l1), ref(l2), True, True, 0.0)   # True,True = along the line (tested)
    if name:
        rp.Name = name
    return _settle(rp, "rect_pattern", v0, "any", [None])

def circ_pattern(feature, count, angle_step=None, axis="+z", center=(0, 0, 0), name=None):
    """Circular pattern: `count` instances, angle_step degrees apart (default 360/count),
    around an axis ('+z' etc. or vector) through `center`. Must change the volume."""
    f = find(feature) if isinstance(feature, str) else feature
    ax = axis_line(axis, center)
    _in_body_of(f)
    v0 = vol()
    step = float(angle_step) if angle_step else 360.0 / int(count)
    cp = sf.AddNewCircPattern(f, 1, int(count), 10.0, step, 1, 1, ref(ax), ref(ax), False, 0.0, True)
    if name:
        cp.Name = name
    return _settle(cp, "circ_pattern", v0, "any", [None])

def mirror(plane="yz", features=None, name=None):
    """Mirror across 'xy'/'yz'/'zx' or a plane/face reference. features=None mirrors the
    whole in-work body; else only the given features (objects or names)."""
    v0 = vol()
    pl = _support(plane)
    try:
        is_ref = pl._oleobj_.GetTypeInfo().GetDocumentation(-1)[0] == "Reference"
    except Exception:
        is_ref = False
    m = sf.AddNewMirror(pl if is_ref else ref(pl))
    for x in features or []:
        m.AddObjectToMirror(find(x) if isinstance(x, str) else x)
    if name:
        m.Name = name
    return _settle(m, "mirror", v0, "+", [None])

def revolve(support, polyline, axis, angle=360.0, cut=False, name=None):
    """Shaft (cut=False) or groove (cut=True): closed `polyline` [(h,v),...] in a sketch on
    `support`, revolved `angle` degrees about the sketch line axis=(h1,v1,h2,v2)."""
    b = work_body()
    s = b.Sketches.Add(_support(support))
    f = s.OpenEdition()
    s.CenterLine = f.CreateLine(*[float(c) for c in axis])
    p = list(polyline)
    for (a, c), (d, e) in zip(p, p[1:] + p[:1]):
        f.CreateLine(a, c, d, e)
    s.CloseEdition()
    part.UpdateObject(s)
    v0 = vol()
    r = sf.AddNewGroove(s) if cut else sf.AddNewShaft(s)
    if angle != 360.0:
        r.FirstAngle.Value = float(angle)
    if name:
        r.Name = name
    return _settle(r, "groove" if cut else "shaft", v0, "-" if cut else "+", [None])

def shell(faces_to_remove, thickness, outer=0.0, name=None):
    """Shell: remove one or more faces (References) and hollow the body, wall `thickness`
    inside (outer adds outside). Must remove material."""
    fs = faces_to_remove if isinstance(faces_to_remove, (list, tuple)) else [faces_to_remove]
    v0 = vol()
    sh = sf.AddNewShell(fs[0], float(thickness), float(outer))
    for x in fs[1:]:
        sh.AddFaceToRemove(x)
    if name:
        sh.Name = name
    return _settle(sh, "shell", v0, "-", [None])

def param(name, value, kind=None):
    """Create or set a user parameter. kind: 'length' (mm, default for numbers), 'angle'
    (deg), 'real', 'integer', 'boolean', 'string' (default from the value type)."""
    ps = part.Parameters
    try:
        p = ps.Item(name)
        if isinstance(value, str):
            p.ValuateFromString(value)
        else:
            p.Value = value
        print(f"param {name} = {p.ValueAsString()} (updated)")
        return p
    except Exception:
        pass
    if kind is None:
        kind = "boolean" if isinstance(value, bool) else "string" if isinstance(value, str) else "length"
    if kind in ("length", "angle"):
        p = ps.CreateDimension(name, kind.upper(), float(value))
    elif kind == "real":
        p = ps.CreateReal(name, float(value))
    elif kind == "integer":
        p = ps.CreateInteger(name, int(value))
    elif kind == "boolean":
        p = ps.CreateBoolean(name, bool(value))
    else:
        p = ps.CreateString(name, str(value))
    print(f"param {name} = {p.ValueAsString()} (new {kind})")
    return p

def formula(target, expression, name=None):
    """Drive a parameter by a formula, e.g. formula('Base\\FirstLimit\\Length', 'Height * 2').
    target: parameter object or name (unique ending, as set_parameters). Updates the part."""
    p = _resolve_param(part, target) if isinstance(target, str) else target
    drv = None
    try:
        drv = p.OptionalRelation
    except Exception:
        pass
    if drv is not None:
        raise RuntimeError(f"{p.Name.split(chr(92), 1)[-1]} is already driven by {drv.Name}: "
                           "delete that relation first")
    path = p.Name.split(chr(92))[1:]
    f = part.Relations.CreateFormula(name or "F_" + "_".join(path[-3:]).replace(" ", "_"), "", p, expression)
    if not f.Activated or not str(f.Value).strip():
        delete(f)
        raise RuntimeError(f"formula '{expression}' was not accepted by CATIA (unknown name or "
                           "bad syntax) and was removed; the parameter is unchanged")
    part.Update()
    print(f"formula {f.Name}: {p.Name.split(chr(92), 1)[-1]} = {expression} -> {p.ValueAsString()}")
    return f

def chamfer(edge_refs, length, angle=45.0, name=None):
    """Length/angle chamfer on one or more edge References."""
    es = edge_refs if isinstance(edge_refs, (list, tuple)) else [edge_refs]
    v0 = vol()
    c = sf.AddNewChamfer(es[0], 0, 1, 0, float(length), float(angle))
    for e in es[1:]:
        c.AddElementToChamfer(e)
    if name:
        c.Name = name
    return _settle(c, "chamfer", v0, "any", [None])

# ---- parametric (fully constrained) sketches with named dimensions
def _dim_names(sk, names):
    out = {}
    ps = part.Parameters
    for i in range(1, ps.Count + 1):
        full = ps.Item(i).Name
        parts_ = full.split(chr(92))
        if sk.Name in parts_ and len(parts_) >= 2 and parts_[-2] in names and parts_[-1] not in ("Mode", "Activity"):
            if parts_[-1] == "Diameter" and parts_[-2] in out:
                continue          # a radius constraint has Radius and Diameter: keep Radius
            out[parts_[-2]] = sk.Name + chr(92) + parts_[-2] + chr(92) + parts_[-1]
    return out

def param_rect(support, x0, y0, w, h, body=None, name=None):
    """Fully constrained rectangle (corner x0,y0, size w x h) whose size and position are
    named dimensions Width, Height, PosX, PosY. Resize later with set_parameters /
    formula on the printed names, e.g. 'Sketch.3\\Width\\Length'. Returns the sketch."""
    b = body or work_body()
    sk = b.Sketches.Add(_support(support))
    if name:
        sk.Name = name
    f = sk.OpenEdition()
    c = [(x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)]
    P = [f.CreatePoint(*xy) for xy in c]
    L = []
    for i in range(4):
        ln = f.CreateLine(*c[i], *c[(i + 1) % 4])
        ln.StartPoint = P[i]
        ln.EndPoint = P[(i + 1) % 4]
        L.append(ln)
    cs = sk.Constraints
    for i, ln in enumerate(L):
        cs.AddMonoEltCst(10 if i % 2 == 0 else 13, ref(ln))      # horizontal / vertical
    ax = sk.AbsoluteAxis
    for cname, cst in (("Width", cs.AddMonoEltCst(5, ref(L[0]))), ("Height", cs.AddMonoEltCst(5, ref(L[1]))),
                       ("PosX", cs.AddBiEltCst(1, ref(P[0]), ref(ax.VerticalReference))),
                       ("PosY", cs.AddBiEltCst(1, ref(P[0]), ref(ax.HorizontalReference)))):
        cst.Name = cname
    cs.Item("Width").Dimension.Value = float(w)
    cs.Item("Height").Dimension.Value = float(h)
    cs.Item("PosX").Dimension.Value = abs(float(x0))
    cs.Item("PosY").Dimension.Value = abs(float(y0))
    sk.CloseEdition()
    part.UpdateObject(sk)
    if cs.BrokenConstraintsCount:
        raise RuntimeError(f"param_rect: {cs.BrokenConstraintsCount} broken constraints in {sk.Name}")
    print(f"param_rect {sk.Name}: dims {_dim_names(sk, ('Width', 'Height', 'PosX', 'PosY'))} "
          "(names appear once a feature uses the sketch; see sketch_info)")
    return sk

def param_circle(support, cx, cy, r, body=None, name=None):
    """Fully constrained circle with named dimensions Radius, PosX, PosY (centre)."""
    b = body or work_body()
    sk = b.Sketches.Add(_support(support))
    if name:
        sk.Name = name
    f = sk.OpenEdition()
    cen = f.CreatePoint(float(cx), float(cy))         # explicit centre: CenterPoint get fails otherwise
    circ = f.CreateClosedCircle(float(cx), float(cy), float(r))
    circ.CenterPoint = cen
    cs = sk.Constraints
    ax = sk.AbsoluteAxis
    for cname, cst in (("Radius", cs.AddMonoEltCst(14, ref(circ))),
                       ("PosX", cs.AddBiEltCst(1, ref(cen), ref(ax.VerticalReference))),
                       ("PosY", cs.AddBiEltCst(1, ref(cen), ref(ax.HorizontalReference)))):
        cst.Name = cname
    cs.Item("Radius").Dimension.Value = float(r)
    cs.Item("PosX").Dimension.Value = abs(float(cx))
    cs.Item("PosY").Dimension.Value = abs(float(cy))
    sk.CloseEdition()
    part.UpdateObject(sk)
    if cs.BrokenConstraintsCount:
        raise RuntimeError(f"param_circle: {cs.BrokenConstraintsCount} broken constraints in {sk.Name}")
    print(f"param_circle {sk.Name}: dims {_dim_names(sk, ('Radius', 'PosX', 'PosY'))}")
    return sk

def dims(sketch_obj):
    """Parameter names of a sketch's named dimensions (after a feature uses it)."""
    sk = find(sketch_obj) if isinstance(sketch_obj, str) else sketch_obj
    cs = sk.Constraints
    names = tuple(cs.Item(i).Name for i in range(1, cs.Count + 1))
    d = _dim_names(sk, names)
    print(f"dims {sk.Name}: {d}")
    return d

# ---- rounded profiles (feed into sketch(**profile))
def _arc_pts(cx, cy, r, a0, a1):
    return ((cx + r * math.cos(math.radians(a0)), cy + r * math.sin(math.radians(a0))),
            (cx + r * math.cos(math.radians(a1)), cy + r * math.sin(math.radians(a1))))

def rounded_rect(x0, y0, w, h, r):
    """Profile dict for sketch(support, **rounded_rect(...)): w x h rectangle, corner radius r."""
    x1, y1 = x0 + w, y0 + h
    lines = [(x0 + r, y0, x1 - r, y0), (x1, y0 + r, x1, y1 - r),
             (x1 - r, y1, x0 + r, y1), (x0, y1 - r, x0, y0 + r)]
    arcs = [(x1 - r, y0 + r, r, 270, 360), (x1 - r, y1 - r, r, 0, 90),
            (x0 + r, y1 - r, r, 90, 180), (x0 + r, y0 + r, r, 180, 270)]
    return {"lines": lines, "arcs": arcs}

def slot(x1, y1, x2, y2, r):
    """Profile dict for sketch(support, **slot(...)): obround slot of radius r between the
    two arc centres (x1, y1) and (x2, y2)."""
    a = math.degrees(math.atan2(y2 - y1, x2 - x1))
    nx, ny = -math.sin(math.radians(a)) * r, math.cos(math.radians(a)) * r
    lines = [(x1 + nx, y1 + ny, x2 + nx, y2 + ny), (x2 - nx, y2 - ny, x1 - nx, y1 - ny)]
    arcs = [(x2, y2, r, a - 90, a + 90), (x1, y1, r, a + 90, a + 270)]
    return {"lines": lines, "arcs": arcs}

# ---- wireframe & surfaces (GSD). Each goes into a geometrical set (default "Geometry"),
# is updated, measured and printed; on failure it is deleted and an error raised.
def gsd_set(name="Geometry"):
    iw = part.InWorkObject
    try:
        hb = part.HybridBodies.Item(name)
    except Exception:
        hb = part.HybridBodies.Add()
        hb.Name = name
    try:
        part.InWorkObject = iw
    except Exception:
        pass
    return hb

def _gsd_add(shape, label, name=None, set_name="Geometry"):
    hb = gsd_set(set_name)
    hb.AppendHybridShape(shape)
    if name:
        shape.Name = name
    try:
        part.UpdateObject(shape)
    except Exception as e:
        delete(shape)
        raise RuntimeError(f"{label} failed and was deleted: {e}")
    ms = ed.GetService("MeasurableService")
    info = ""
    for kind, fn in (("area", lambda: f"area {ms.GetMeasurable(ref(shape), 10).GetArea() * 1e6:.3f} mm2"),
                     ("length", lambda: f"length {ms.GetMeasurable(ref(shape), 4).GetLength():.3f} mm")):
        try:
            v = fn()
            if not v.endswith(" 0.000 mm2"):
                info = v
                break
        except Exception:
            pass
    print(f"{label} {shape.Name}: {info or 'created'}")
    return shape

def _r_(o):
    if _is_ref(o):
        return o
    if isinstance(o, str):
        o = _support(o) if o.lower() in _PLANES else find(o)
    return ref(o)

def _is_ref(o):
    try:
        return o._oleobj_.GetTypeInfo().GetDocumentation(-1)[0] == "Reference"
    except Exception:
        return False

def point(x, y, z, name=None, set_name="Geometry"):
    return _gsd_add(hsf.AddNewPointCoord(float(x), float(y), float(z)), "point", name, set_name)

def line(p1, p2, name=None, set_name="Geometry"):
    """Line between two points (objects, names or (x,y,z) tuples)."""
    a = point(*p1, set_name=set_name) if isinstance(p1, tuple) else p1
    b = point(*p2, set_name=set_name) if isinstance(p2, tuple) else p2
    return _gsd_add(hsf.AddNewLinePtPt(_r_(a), _r_(b)), "line", name, set_name)

def plane_offset(base="xy", distance=10.0, flip=False, name=None, set_name="Geometry"):
    """Plane parallel to 'xy'/'yz'/'zx' (or a plane/face) at `distance`."""
    return _gsd_add(hsf.AddNewPlaneOffset(_r_(base), float(distance), bool(flip)), "plane", name, set_name)

def circle(center, radius, support="xy", name=None, set_name="Geometry"):
    """Circle: center point (object/name/(x,y,z)) on a support plane."""
    c = point(*center, set_name=set_name) if isinstance(center, tuple) else center
    return _gsd_add(hsf.AddNewCircleCtrRad(_r_(c), _r_(support), False, float(radius)),
                    "circle", name, set_name)

def extrude(profile, length, direction="+z", second=0.0, name=None, set_name="Geometry"):
    """Surface extruded from a curve/sketch along '+z' etc. or a vector."""
    d = _DIRS[direction.lower()] if isinstance(direction, str) else tuple(direction)
    e = hsf.AddNewExtrude(_r_(profile), float(length), float(second),
                          hsf.AddNewDirectionByCoord(*[float(c) for c in d]))
    return _gsd_add(e, "extrude", name, set_name)

def revolve_surface(profile, axis_line_obj, angle=360.0, name=None, set_name="Geometry"):
    """Surface of revolution of a curve about a line (axis_line('+z', through=...))."""
    return _gsd_add(hsf.AddNewRevol(_r_(profile), 0.0, float(angle), _r_(axis_line_obj)),
                    "revolve", name, set_name)

def loft_surface(sections, name=None, set_name="Geometry"):
    """Multi-section surface through closed or open curves (in order)."""
    lo = hsf.AddNewLoft()
    for s in sections:
        lo.AddSectionToLoft(_r_(s), 1, None)
    return _gsd_add(lo, "loft", name, set_name)

def fill(boundary, name=None, set_name="Geometry"):
    """Fill surface bounded by a closed curve (or list of curves forming a loop)."""
    f = hsf.AddNewFill()
    for b in (boundary if isinstance(boundary, (list, tuple)) else [boundary]):
        f.AddBound(_r_(b))
    return _gsd_add(f, "fill", name, set_name)

def join(elements, name=None, set_name="Geometry"):
    """Join surfaces or curves into one element."""
    es = list(elements)
    j = hsf.AddNewJoin(_r_(es[0]), _r_(es[1]))
    for e in es[2:]:
        j.AddElement(_r_(e))
    j.SetConnex(False)
    return _gsd_add(j, "join", name, set_name)

def close_surface(surface, name=None):
    """Solid from a closed surface (join it first), in the in-work body. Must add volume."""
    v0 = vol()
    c = sf.AddNewCloseSurface(_r_(surface))
    if name:
        c.Name = name
    return _settle(c, "close_surface", v0, "+", [None])

def thick_surface(surface, thickness, name=None):
    """Solid by thickening a surface by `thickness`, in the in-work body. Must add volume."""
    v0 = vol()
    t = sf.AddNewThickSurface(_r_(surface), 0, float(thickness), 0.0)
    if name:
        t.Name = name
    return _settle(t, "thick_surface", v0, "+", [None])

def loft_solid(section_sketches, name=None):
    """Multi-section solid through closed sketches (circles work; square sections may fail
    on this CATIA version). Must add volume."""
    v0 = vol()
    lo = sf.AddNewLoft()
    h = lo.HybridShape
    for s in section_sketches:
        h.AddSectionToLoft(_r_(s), 1, None)
    if name:
        lo.Name = name
    return _settle(lo, "loft_solid", v0, "+", [None])

def section(body=None, plane="xy", offset=0.0, slab=0.1):
    """Cross-section of a body (name, default main body) by 'xy'/'yz'/'zx' at `offset` mm:
    outline length (exact, from the intersection) and area (volume of a copy intersected
    with a `slab` mm slab centred on the plane, divided by slab: exact for walls normal to
    the plane). Everything temporary is deleted again. Returns (area_mm2, outline_mm)."""
    b = part.Bodies.Item(body) if body else part.MainBody
    iw = part.InWorkObject
    ms = ed.GetService("MeasurableService")
    temp, bodies = [], []
    try:
        hb = construction_set()
        pl = hsf.AddNewPlaneOffset(ref(_support(plane)), float(offset), False)
        hb.AppendHybridShape(pl); part.UpdateObject(pl); temp.append(pl)
        x = hsf.AddNewIntersection(ref(b), ref(pl))
        hb.AppendHybridShape(x); temp.append(x)
        try:
            part.UpdateObject(x)
            outline = ms.GetMeasurable(ref(x), 4).GetLength()
        except Exception:
            outline = 0.0
        cp = _paste_copy(b); cp.Name = "MCP_TmpSec"; bodies.append(cp)
        sb = part.Bodies.Add(); sb.Name = "MCP_TmpSlab"; bodies.append(sb)
        part.InWorkObject = sb
        sk = sb.Sketches.Add(ref(pl)); f = sk.OpenEdition()
        q = [(-1e4, -1e4), (1e4, -1e4), (1e4, 1e4), (-1e4, 1e4)]
        for (a, c), (d, e) in zip(q, q[1:] + q[:1]):
            f.CreateLine(a, c, d, e)
        sk.CloseEdition()
        pd = sf.AddNewPad(sk, slab / 2.0); pd.IsSymmetric = True; part.UpdateObject(pd)
        part.InWorkObject = cp
        op = sf.AddNewIntersect(sb)
        try:
            part.UpdateObject(op)
            area = vol(cp) / slab
        except Exception:
            area = 0.0   # plane misses the body
    finally:
        for o in bodies + temp[::-1]:
            try:
                delete(o)
            except Exception:
                pass
        try:
            part.InWorkObject = iw
        except Exception:
            pass
        try:
            part.Update()
        except Exception:
            pass
    print(f"section of {b.Name} at {plane} {offset:+g} mm: area {area:.3f} mm2, outline {outline:.3f} mm")
    return area, outline
'''


_HELPERS_CODE = compile(HELPERS, "<helpers>", "exec")   # a typo in HELPERS fails at startup


def _exec_python(code: str, reset: bool, report: bool) -> str:
    app = _app()
    if reset or _state["globals"] is None:
        _state["globals"] = {
            "win32com": win32com,
            "pythoncom": pythoncom,
            "__name__": "__catia_mcp__",
        }
    g = _state["globals"]
    g["catia"] = app
    g.pop("result", None)
    # helpers are re-bound every call so `part` always is the active part
    with contextlib.suppress(Exception):   # runtime only (e.g. no Part open); syntax checked at import
        exec(_HELPERS_CODE, g)
    g["_resolve_param"] = _resolve_param
    g["component_part"] = lambda path: _part_at(path)[0]   # Part of product component '1', '1/2'
    g["_paste_copy"] = lambda body: _paste_copy(g["part"], body)
    g["_topo_data"] = _topo_data
    g["pick_face"] = lambda target, side=None, kind=None, near=None: \
        _pick_face(g["part"], target, side, kind, near)
    g["pick_edge"] = lambda target, kind=None, direction=None, near=None: \
        _pick_edge(g["part"], target, kind, direction, near)
    before = _snapshot() if report else None
    buf = io.StringIO()
    failed = None
    try:
        with contextlib.redirect_stdout(buf):
            exec(compile(code, "<catia>", "exec"), g)
    except Exception as e:
        tb = traceback.format_exc()
        failed = f"{tb}\n{_com_msg(e)}"
    out = buf.getvalue().strip()
    if failed is None and "result" in g:
        out += f"\nresult = {g['result']!r}"
    rep = _change_report(before, _snapshot()) if report else ""
    if failed is not None:
        raise ToolError(f"{out}\n{failed}\n\n{rep}".strip())
    return f"{out or '(ok, no output)'}\n\n{rep}".strip()


@_tool(WRITE)
async def execute_python(code: str, reset: bool = False, report: bool = True) -> str:
    """Run Python against CATIA. `catia` is the CATIA.Application COM object.

    Preloaded every call: part (active Part), ed, sel, sf (ShapeFactory),
    hsf (HybridShapeFactory), oe (OriginElements), ref(o), find(name), faces(obj),
    edges(obj), vol(o=None), delete(*objs), rect_sketch(support, x0, y0, w, h),
    pick_face(target, side='+z'|kind=|near=), pick_edge(target, kind=|direction=|near=),
    and self-checking sketch(), pad(), pocket(), hole(), fillet(), chamfer() (recipes('modelling')).
    print() output is returned; a variable named `result` is also returned.
    Your own variables persist between calls unless reset=True. With report=True
    (default) the reply ends with a change report comparing the active Part before
    and after (tree, parameters, volume, area, COG, failed features); set
    report=False for speed on huge parts. Errors are returned as a tool error that
    still includes the change report. Call recipes() for tested feature code.
    """
    return _notes() + await _run("execute_python", _exec_python, code, reset, report)


# ---------------------------------------------------------------- vbscript
def _vbscript(code: str, function: str, language: str, args=None) -> str:
    app = _app()
    lang = LANG.get(language.lower())
    if lang is None:
        raise ToolError(f"language must be one of {list(LANG)}")
    try:
        res = app.SystemService.Evaluate(code, lang, function, list(args or []))
    except pythoncom.com_error as e:
        raise ToolError(
            f"{_com_msg(e)}\n(VBScript, not VBA: no type suffixes like 0#, no 'As' in Dim)"
        ) from e
    return res


@_tool(WRITE)
async def run_vbscript(code: str, function: str = "CATMain", language: str = "vbscript") -> str:
    """Run a CATScript/VBScript macro inside CATIA via SystemService.Evaluate.

    `code` must define the entry `function` (default CATMain). Its return value
    (if it is a Function) is returned. Use it for methods that fill arrays
    (GetInertiaMatrix, GetBoundingBox, GetAbsoluteAxisData, Viewpoint3D.GetOrigin).
    """
    res = await _run("run_vbscript", _vbscript, code, function, language)
    return _notes() + ("(ok)" if res is None else repr(res))


# ---------------------------------------------------------------- parameters
def _all_params(part):
    ps = part.Parameters
    return ps, [ps.Item(i) for i in range(1, ps.Count + 1)]


def _resolve_param(part, name: str):
    """Exact full name, exact name without part prefix, or a unique '\\'-suffix match."""
    _, items = _all_params(part)
    key = name.replace("/", "\\").strip("\\")
    for p in items:
        if p.Name == key or _short(p.Name) == key:
            return p
    hits = [p for p in items if p.Name.endswith("\\" + key)]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ToolError(f"No parameter matches '{name}'. Use parameters() to list them.")
    raise ToolError(
        f"'{name}' is ambiguous ({len(hits)} matches): "
        + ", ".join(_short(p.Name) for p in hits[:12])
        + ". Give more of the path, e.g. 'Pad.1\\FirstLimit\\Length'."
    )


def _parameters(filter: str, user_only: bool, include_internal: bool, limit: int) -> str:
    part = _need_part()
    _, items = _all_params(part)
    rows = []
    f = filter.lower().replace("/", "\\")
    for p in items:
        sn = _short(p.Name)
        user = sn.count("\\") == 0
        if user_only and not user:
            continue
        leaf = sn.rsplit("\\", 1)[-1]
        if not include_internal and not user and (leaf in ("Activity", "Mode") or leaf.startswith("ThickThin")):
            continue
        if f and f not in sn.lower():
            continue
        flags = []
        if _safe(lambda: p.ReadOnly, False):
            flags.append("read-only")
        if _safe(lambda: p.OptionalRelation, None) is not None:
            flags.append("driven by relation")
        rows.append(f"{sn} = {_safe(lambda: p.ValueAsString())}"
                    + (f"  [{', '.join(flags)}]" if flags else ""))
    head = f"{len(rows)} parameters" + (f" matching '{filter}'" if filter else "")
    more = f"\n... {len(rows) - limit} more (narrow with filter)" if len(rows) > limit else ""
    return head + "\n" + "\n".join(rows[:limit]) + more


@_tool(READ)
async def parameters(filter: str = "", user_only: bool = False,
                     include_internal: bool = False, limit: int = 200) -> str:
    """List parameters of the active Part with their values, e.g. pad lengths, pocket
    depths, hole diameters, sketch constraint dimensions and user parameters.

    filter: case-insensitive substring of the path (e.g. 'Bracket_Pad', 'Length').
    Names are shown without the part prefix, which is how set_parameters takes them.
    Activity/Mode/ThickThin entries are hidden unless include_internal=True.
    """
    return _notes() + await _run("parameters", _parameters, filter, user_only, include_internal, limit)


def _update_and_check(part) -> str:
    try:
        part.Update()
        return "part.Update(): ok"
    except Exception as e:
        return f"part.Update() FAILED: {_com_msg(e)}"


def _assign(p, val):
    """Set a parameter from a number, bool or string ('45', '12.5', '25mm', '30deg', 'true')."""
    kind = _typename(p)
    if isinstance(val, bool) or (isinstance(val, str) and val.strip().lower() in ("true", "false")
                                 and "Bool" in kind):
        p.Value = val if isinstance(val, bool) else val.strip().lower() == "true"
        return
    if "Str" in kind:
        p.Value = str(val)
        return
    n = float(val) if isinstance(val, (int, float)) else _num(val)
    if n is not None:
        p.Value = n            # model units: mm, deg
    else:
        p.ValuateFromString(str(val))


def _set_params(values: dict, update: bool) -> str:
    part = _need_part(write=True)
    lines = []
    for name, val in values.items():
        p = _resolve_param(part, name)
        old = _safe(lambda: p.ValueAsString())
        _assign(p, val)
        lines.append(f"{_short(p.Name)}: {old} -> {_safe(lambda: p.ValueAsString())}")
    if update:
        lines.append(_update_and_check(part))
    return "\n".join(lines)


@_tool(WRITE)
async def set_parameters(values: StrMap, update: bool = True) -> str:
    """Set one or more parameters of the active Part, then update and report the change.

    values: {name: value}. Name is a full path ('PartBody\\Pad.1\\FirstLimit\\Length'), or
    any unique ending ('Pad.1\\FirstLimit\\Length'; a bare 'Length' only if unique).
    Numbers are in model units (mm for lengths, deg for angles); strings are parsed with
    units, e.g. '25mm', '30deg'. Parameters driven by a formula cannot be set.
    """
    return _notes() + await _run("set_parameters", _reported, _set_params, values, update)


# ---------------------------------------------------------------- update / failed features
def _delete_objs(objs):
    sel = _app().ActiveEditor.Selection
    done, failed = [], []
    for key, o in objs:
        try:
            sel.Clear(); sel.Add(o); sel.Delete()
            done.append(key)
        except Exception as e:
            failed.append(f"{key} ({_com_msg(e)})")
        finally:
            with contextlib.suppress(Exception):
                sel.Clear()
    return done, failed


def _update_part(delete_failed: bool) -> str:
    part = _need_part(write=True)
    lines = [_update_and_check(part)]
    items = _walk(part)
    bad = [(k, o) for k, o, kind in items
           if kind in ("shape", "gsd") and _safe(lambda o=o: part.IsUpToDate(o), True) is False]
    if not bad:
        lines.append("All features up to date.")
        return "\n".join(lines)
    lines.append(f"Not up to date / failed: {[k for k, _ in bad]}")
    if delete_failed:
        done, failed = _delete_objs(list(reversed(bad)))
        lines.append(f"Deleted: {done}" + (f"; could not delete: {failed}" if failed else ""))
        lines.append(_update_and_check(part))
    else:
        lines.append("Pass delete_failed=True to delete them, or fix their inputs.")
    return "\n".join(lines)


@_tool(WRITE)
async def update_part(delete_failed: bool = False) -> str:
    """Recompute the active Part and list features that failed or are not up to date.
    delete_failed=True deletes those features (a failed feature blocks every later update)."""
    return _notes() + await _run("update_part", _reported, _update_part, delete_failed)


# ---------------------------------------------------------------- checkpoint / rollback
def _checkpoint(name: str) -> str:
    part = _need_part()
    try:
        items = _walk(part, limit=10 ** 9)
    except Exception as e:
        raise ToolError(f"Could not read the tree: {_com_msg(e)}") from e
    _, params = _all_params(part)
    cp = {
        "part": part.Name,
        "time": time.strftime("%H:%M:%S"),
        "tree": [k for k, _, _ in items],
        "params": {p.Name: _safe(lambda p=p: p.ValueAsString(), None) for p in params},
        "inertia": _safe(lambda: _inertia(part), None),
        "in_work": _safe(lambda: part.InWorkObject.Name, None),
    }
    _state["checkpoints"][name] = cp
    return (f"Checkpoint '{name}' at {cp['time']}: {len(cp['tree'])} tree items, "
            f"{len(cp['params'])} parameters, inertia {cp['inertia']}")


@_tool(READ)
async def checkpoint(name: str = "default") -> str:
    """Remember the active Part's tree and every parameter value under `name`
    (in this server's memory only, nothing is written to CATIA). rollback(name) later
    undoes what was done since. Take one before any multi-step modelling job."""
    return _notes() + await _run("checkpoint", _checkpoint, name)


def _rollback(name: str, dry_run: bool) -> str:
    cp = _state["checkpoints"].get(name)
    if cp is None:
        raise ToolError(f"No checkpoint '{name}'. Have: {list(_state['checkpoints']) or 'none'}")
    part = _need_part(write=True)
    if part.Name != cp["part"]:
        raise ToolError(f"Checkpoint '{name}' was taken on '{cp['part']}', the active part is '{part.Name}'.")
    items = _walk(part, limit=10 ** 9)
    old = set(cp["tree"])
    new_keys = {k for k, _, _ in items if k not in old}

    def container_is_new(key):
        # "Body/Feat" -> "body Body"; "Set/Sub/Elem" -> "set Set" / "set Set/Sub"
        if "/" not in key or key.startswith(("rel ", "param ")):
            return False
        parts = key.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            path = "/".join(parts[:i])
            if f"body {path}" in new_keys or f"set {path}" in new_keys:
                return True
        return False

    to_delete = [(k, o) for k, o, _ in items if k in new_keys and not container_is_new(k)]
    now_keys = {k for k, _, _ in items}
    missing = [k for k in cp["tree"] if k not in now_keys]
    lines = [f"Rollback to '{name}' ({cp['time']})" + (" - DRY RUN, nothing changed" if dry_run else "")]
    lines.append(f"Delete (added since): {[k for k, _ in to_delete] or 'nothing'}")
    if dry_run:
        _, params = _all_params(part)
        diffs = [f"{_short(p.Name)}: {_safe(lambda p=p: p.ValueAsString())} -> {cp['params'][p.Name]}"
                 for p in params if p.Name in cp["params"]
                 and _safe(lambda p=p: p.ValueAsString(), None) != cp["params"][p.Name]]
        lines.append(f"Restore parameters: {diffs or 'none'}")
    else:
        # relations first (they may drive values), then features, newest first
        to_delete.sort(key=lambda ko: 0 if ko[0].startswith("rel ") else 1)
        rels = [x for x in to_delete if x[0].startswith("rel ")]
        rest = list(reversed([x for x in to_delete if not x[0].startswith("rel ")]))
        done, failed = _delete_objs(rels + rest)
        if failed:
            lines.append(f"Could not delete: {failed}")
        _, params = _all_params(part)
        restored, rfail = [], []
        for p in params:
            want = cp["params"].get(p.Name)
            if want is None:
                continue
            have = _safe(lambda p=p: p.ValueAsString(), None)
            if have == want:
                continue
            try:
                p.ValuateFromString(want)
                restored.append(f"{_short(p.Name)}: {have} -> {want}")
            except Exception as e:
                rfail.append(f"{_short(p.Name)} ({_com_msg(e)})")
        lines.append(f"Restored parameters: {restored or 'none needed'}")
        if rfail:
            lines.append(f"Could not restore: {rfail}")
        lines.append(_update_and_check(part))
        iw = cp.get("in_work")
        if iw and _safe(lambda: part.InWorkObject.Name, None) != iw:
            try:
                obj = _safe(lambda: part.Bodies.Item(iw), None) or part.FindObjectByName(iw)
                part.InWorkObject = obj
                lines.append(f"In-work object restored: {iw}")
            except Exception as e:
                lines.append(f"Could not restore in-work object {iw}: {_com_msg(e)}")
        now = _safe(lambda: _inertia(part), None)
        if cp["inertia"] and now:
            same = abs(now["volume_mm3"] - cp["inertia"]["volume_mm3"]) < 1e-3 and \
                abs(now["area_mm2"] - cp["inertia"]["area_mm2"]) < 1e-3
            lines.append(("MATCH: " if same else "MISMATCH: ")
                         + f"volume {now['volume_mm3']} (checkpoint {cp['inertia']['volume_mm3']}), "
                         + f"area {now['area_mm2']} (checkpoint {cp['inertia']['area_mm2']})")
    if missing:
        lines.append(f"Deleted since the checkpoint, NOT restorable: {missing}")
    lines.append("Not covered: colour/show state, renames, edits that are not parameter values "
                 "(e.g. sketch geometry, changed feature inputs).")
    return "\n".join(lines)


@_tool(WRITE)
async def rollback(name: str = "default", dry_run: bool = False) -> str:
    """Undo work done since checkpoint(name): deletes every body, sketch, feature, set,
    GSD element, user parameter and relation added since, restores all parameter values,
    updates, and checks volume/area against the checkpoint. dry_run=True only lists
    what would happen. Things deleted since the checkpoint cannot be brought back."""
    return _notes() + await _run("rollback", _reported, _rollback, name, dry_run)


# ---------------------------------------------------------------- measure
_MEASURE_VBS = r'''
Function N(x)
N = Replace(CStr(x), ",", ".")
End Function
Function J(a)
Dim s, i
s = ""
For i = LBound(a) To UBound(a)
If i > LBound(a) Then s = s & ";"
s = s & N(a(i))
Next
J = s
End Function
Function M(o)
Dim ed, ie, ib, mm(8), pm(2), ax(8), bo(2), bl(2)
Set ed = CATIA.ActiveEditor
Set ie = ed.GetService("InertiaService").GetInertiaElement(o)
ie.GetInertiaMatrix mm
ie.GetPrincipalMoments pm
ie.GetPrincipalAxes ax
Set ib = ed.GetService("InertiaBoxService").GetInertiaBoxElement(o)
ib.GetBoundingBox bo, bl
M = J(mm) & "|" & J(pm) & "|" & J(ax) & "|" & J(bo) & "|" & J(bl)
End Function
'''


_FAR = 1.0e6  # mm; far probe point distance for extents


def _xyz_box(part, obj):
    """Exact axis-aligned extents (mm) of a part/body/feature/GSD element.

    For each of the 6 directions the nearest point of the geometry to a point far away
    on that side (MeasurableBetween.DistanceMinToPoint) is the extreme point; a second
    probe aimed through the first hit removes the off-axis error. Nothing is created
    in the model. Returns {"min": [x,y,z], "max": [x,y,z], "size": [...], "points": {...}}.
    """
    if _safe(lambda: part.IsUpToDate(part), True) is False:
        # measured after UpdateObject only, bodies give stale extents or fail
        raise ToolError("The part is not up to date, so the box would be stale. "
                        "Run update_part (or part.Update()) first.")
    ed = _app().ActiveEditor
    m = ed.GetService("MeasurableService").GetMeasurable(part.CreateReferenceFromObject(obj), 1)
    c = _safe(lambda: _inertia(obj)["cog_mm"], [0.0, 0.0, 0.0])
    if not isinstance(c, list):
        c = [0.0, 0.0, 0.0]
    lo, hi, pts = [0.0] * 3, [0.0] * 3, {}
    for axis in range(3):
        for sign in (1, -1):
            aim = list(c)
            hit = None
            for _ in range(2):
                aim[axis] = sign * _FAR
                d, x, y, z = m.DistanceMinToPoint(*aim)
                hit = [x, y, z]
                aim = list(hit)
            (hi if sign > 0 else lo)[axis] = hit[axis]
            pts[("+" if sign > 0 else "-") + "xyz"[axis]] = [round(v, 3) for v in hit]
    return {"min": [round(v, 3) for v in lo], "max": [round(v, 3) for v in hi],
            "size": [round(h - l, 3) for l, h in zip(lo, hi)], "points": pts}


def _bbox(target: str) -> str:
    part = _need_part()
    obj = part if not target else part.FindObjectByName(target)
    b = _xyz_box(part, obj)
    return (f"Target: {target or part.Name}\nX/Y/Z box (mm): min {b['min']}  max {b['max']}  "
            f"size {b['size']}\nExtreme points: {b['points']}")


@_tool(READ)
async def bounding_box(target: str = "") -> str:
    """Exact X/Y/Z-aligned bounding box (mm) of the active Part, or of a body, feature or
    geometrical-set element by name: min, max, size, and the extreme point on each side.
    Curved faces are handled exactly (no tessellation); nothing is added to the model.
    For a single feature it measures that feature's own shape (for a pocket or hole:
    the material it removes), not the body."""
    return _notes() + await _run("bounding_box", _bbox, target)


def _measure(target: str, density: float = 0.0) -> str:
    part = _need_part()
    obj = part if not target else part.FindObjectByName(target)
    lines = [f"Target: {target or part.Name} ({_typename(obj)})"]
    ine = _inertia(obj)
    lines.append(f"Inertia: {ine}")
    raw = _safe(lambda: _app().ActiveEditor.GetService("InertiaService").GetInertiaElement(obj), None)
    rm, rv = (_safe(lambda: float(raw.GetMass()), 0.0), _safe(lambda: float(raw.GetVolume()), 0.0)) \
        if raw is not None else (0.0, 0.0)
    if rm > 0 and rv > 0:
        lines.append(f"Density implied by CATIA's mass: {rm / rv:.0f} kg/m3 "
                     "(the applied material, or CATIA's default density when none is applied)")
    if _tab_part() is None and _state.get("focus"):   # component of a product (focus_part)
        path = _state["focus"]["path"]
        lines.append(f"(component [{path}] of the active product: values here are in the part's own "
                     "coordinates)")
        if not target:
            occ = _safe(lambda: _occ_inertia(_occ_at(path)), None)
            if isinstance(occ, dict):
                lines.append(f"In the product: COG {occ['cog_mm']} mm (assembly coordinates), "
                             f"mass {occ['mass_kg']} kg")
    if density:
        lines.append(f"Mass at {density:g} kg/m3: {round(ine['volume_mm3'] * 1e-9 * density, 6)} kg "
                     f"(CATIA's own mass uses its material density: {ine['mass_kg']} kg)")
    try:
        b = _xyz_box(part, obj)
        lines.append(f"X/Y/Z box (mm): min {b['min']}  max {b['max']}  size {b['size']}")
    except Exception as e:
        lines.append(f"X/Y/Z box unavailable: {_com_msg(e)}")
    try:
        raw = _vbscript(_MEASURE_VBS, "M", "vbscript", [obj])
        mm, pm, ax, bo, bl = ([float(x) for x in s.split(";")] for s in raw.split("|"))
        lines.append("Inertia matrix about COG (kg*mm2): "
                     + str([[round(mm[r * 3 + c] * 1e6, 3) for c in range(3)] for r in range(3)]))
        lines.append(f"Principal moments (kg*mm2): {[round(x * 1e6, 3) for x in pm]}")
        lines.append("Principal axes (unit vectors): "
                     + str([[round(ax[r * 3 + c], 4) for c in range(3)] for r in range(3)]))
        lines.append(f"Inertia box (aligned to principal axes, NOT X/Y/Z) size mm: "
                     f"{[round(x * 1000, 3) for x in bl]}, origin mm: {[round(x * 1000, 3) for x in bo]}")
    except Exception as e:
        lines.append(f"Matrix/axes/box unavailable: {_com_msg(e)}")
    if not target:
        for i in range(1, part.Bodies.Count + 1):
            b = part.Bodies.Item(i)
            v = _safe(lambda b=b: _inertia(b)["volume_mm3"])
            lines.append(f"Body {b.Name}: volume {v} mm3")
    return "\n".join(lines)


@_tool(READ)
async def measure(target: str = "", density: float = 0.0) -> str:
    """Mass properties of the active Part, or of one body/feature by name: volume, area,
    mass, COG, exact X/Y/Z bounding box, inertia matrix, principal moments and axes, and
    the inertia box (aligned to principal axes). For the whole part also lists each body's
    volume. Units: mm, kg. density (kg/m3, e.g. 2700 aluminium, 7850 steel) adds the mass
    for that material without changing the model."""
    return _notes() + await _run("measure", _measure, target, density)


# ---------------------------------------------------------------- find / select
def _find(pattern: str, type: str, select: bool, limit: int) -> str:
    part = _need_part()
    sel = _app().ActiveEditor.Selection
    sel.Clear()
    q = f"Name={pattern},all" if not type else f".{type}.Name={pattern},all"
    try:
        sel.Search(q)
    except Exception as e:
        raise ToolError(f"Search '{q}' failed: {_com_msg(e)}") from e
    n = int(sel.Count)
    rows = []
    for i in range(1, min(n, limit) + 1):
        it = sel.Item(i)
        v = _safe(lambda: it.Value, None)
        nm = _safe(lambda: v.Name) if v is not None else "?"
        flag = ""
        if v is not None and _safe(lambda: part.IsUpToDate(v), True) is False:
            flag = "  NOT UP TO DATE"
        rows.append(f"  {nm}  ({_safe(lambda: it.Type)}){flag}")
    if not select:
        sel.Clear()
    head = f"{n} found for '{q}'" + (" (left selected and highlighted in CATIA)" if select and n else "")
    return head + ("\n" + "\n".join(rows) if rows else "") + (f"\n  ... {n - limit} more" if n > limit else "")


@_tool(READ)
async def find(pattern: str = "*", type: str = "", select: bool = False, limit: int = 100) -> str:
    """Search the active editor's tree by name with wildcards, e.g. find('*Hole*'),
    find('*', type='Pad'), find('Sketch*', type='Sketch'). Returns name and type.
    select=True leaves the hits selected so they highlight in CATIA (selection only,
    the model is not changed)."""
    return _notes() + await _run("find", _find, pattern, type, select, limit)


# ---------------------------------------------------------------- screenshot
VIEWS = {
    # name: (sight direction, up direction); "from +x" means the camera sits on +X
    "iso": ((-1.0, -1.0, -1.0), (0.0, 0.0, 1.0)),
    "iso2": ((1.0, -1.0, -1.0), (0.0, 0.0, 1.0)),
    "top": ((0.0, 0.0, -1.0), (0.0, 1.0, 0.0)),
    "bottom": ((0.0, 0.0, 1.0), (0.0, 1.0, 0.0)),
    "+x": ((-1.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
    "-x": ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
    "+y": ((0.0, -1.0, 0.0), (0.0, 0.0, 1.0)),
    "-y": ((0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
}


def _capture(viewer, path):
    with contextlib.suppress(FileNotFoundError):
        os.remove(path)
    viewer.CaptureToFile(CAPTURE_JPEG, path)
    if not os.path.exists(path):
        raise ToolError("CaptureToFile did not write a file")


def _set_planes_hidden(part, hide: bool, saved=None):
    """Hide origin planes so Reframe fits the geometry; returns their previous state."""
    sel = _app().ActiveEditor.Selection
    oe = part.OriginElements
    planes = [oe.PlaneXY, oe.PlaneYZ, oe.PlaneZX]
    if saved is None:
        saved = []
        for pl in planes:
            sel.Clear(); sel.Add(pl)
            saved.append(_safe(lambda: sel.VisProperties.GetShow(0)[1], 0))
    for pl, was in zip(planes, saved):
        sel.Clear(); sel.Add(pl)
        sel.VisProperties.SetShow(1 if hide else was)
    sel.Clear()
    return saved


def _screenshot(view: str, views: list[str] | None, reframe: bool, size: int, hide_planes: bool) -> str:
    from PIL import Image as PImage, ImageDraw

    app = _app()
    viewer = app.ActiveWindow.ActiveViewer
    names = [v.lower() for v in (views or ([view] if view else ["current"]))]
    bad = [v for v in names if v != "current" and v not in VIEWS]
    if bad:
        raise ToolError(f"Unknown view(s) {bad}. Use: current, {', '.join(VIEWS)}")
    tmp = tempfile.gettempdir()
    restore_cam = None
    part = _tab_part()
    planes_saved = None
    shots = []
    win = app.ActiveWindow
    layout = _safe(lambda: win.Layout, None)
    try:
        if layout not in (None, 1):   # tree drawn over the 3D view: hide it for the capture
            with contextlib.suppress(Exception):
                win.Layout = 1
        if any(v != "current" for v in names):
            restore_cam = viewer.NewCamera()
        if hide_planes and part is not None and (reframe or any(v != "current" for v in names)):
            planes_saved = _safe(lambda: _set_planes_hidden(part, True), None)
        for i, v in enumerate(names):
            if v != "current":
                sight, up = VIEWS[v]
                vp = viewer.Viewpoint3D
                vp.PutSightDirection(sight)
                vp.PutUpDirection(up)
                viewer.Reframe()
            elif reframe:
                viewer.Reframe()
            viewer.Update()
            p = os.path.join(tmp, f"catia_mcp_capture_{i}.jpg")
            _capture(viewer, p)
            if v != "current":
                f = _fill_factor(p)
                if f > 1.3:   # Reframe leaves wide margins: zoom about the centre once
                    vp = viewer.Viewpoint3D
                    vp.Zoom = vp.Zoom * f
                    viewer.Update()
                    _capture(viewer, p)
            shots.append((v, p))
    finally:
        if planes_saved is not None and part is not None:
            with contextlib.suppress(Exception):
                _set_planes_hidden(part, False, planes_saved)
        if restore_cam is not None:
            with contextlib.suppress(Exception):
                viewer.Viewpoint3D = restore_cam.Viewpoint3D
                viewer.Update()
        if layout not in (None, 1):
            with contextlib.suppress(Exception):
                win.Layout = layout
    out = os.path.join(tmp, "catia_mcp_capture.jpg")
    imgs = []
    for v, p in shots:
        im = PImage.open(p).convert("RGB")
        imgs.append((v, _autocrop(im)))
    if len(imgs) == 1:
        im = imgs[0][1]
        im.thumbnail((size, size))
        im.save(out, quality=85)
        return out
    cols = 2 if len(imgs) <= 4 else 3
    rows = math.ceil(len(imgs) / cols)
    cell = max(200, size // cols)
    sheet = PImage.new("RGB", (cols * cell, rows * cell), "white")
    draw = ImageDraw.Draw(sheet)
    for i, (v, im) in enumerate(imgs):
        k = min((cell - 10) / im.width, (cell - 30) / im.height)
        im = im.resize((max(1, int(im.width * k)), max(1, int(im.height * k))), PImage.LANCZOS)
        x, y = (i % cols) * cell, (i // cols) * cell
        sheet.paste(im, (x + (cell - im.width) // 2, y + 25 + (cell - 30 - im.height) // 2))
        draw.text((x + 8, y + 6), f"view: {v}", fill="black")
        draw.rectangle([x, y, x + cell - 1, y + cell - 1], outline=(200, 200, 200))
    sheet.save(out, quality=85)
    return out


def _model_box(im):
    """Bounding box of the model (dark outline pixels) or None; see _autocrop."""
    w, h = im.size
    dark = im.convert("L").point(lambda x: 255 if x < 110 else 0)
    full = dark.getbbox()
    if not full:
        return None
    masked = dark.copy()
    cx0, cy0 = w - 320, h - 620   # axis compass zone (fixed pixel size, bottom right)
    masked.paste(0, (cx0, cy0, w, h))
    box = masked.getbbox()
    if box is None:   # only the compass is dark: empty scene, do not crop onto it
        return None
    if box[2] > cx0 - 20 and box[3] > cy0:   # model touches the zone: keep all
        box = full
    return box


def _fill_factor(path):
    """Zoom factor (about the image centre) that makes the model fill ~85% of the frame."""
    from PIL import Image as PImage
    im = PImage.open(path)
    box = _model_box(im)
    if box is None:
        return 1.0
    w, h = im.size
    cx, cy = w / 2, h / 2
    ex = max(abs(box[0] - cx), abs(box[2] - cx), 1)
    ey = max(abs(box[1] - cy), abs(box[3] - cy), 1)
    return min(0.42 * w / ex, 0.42 * h / ey, 8.0)


def _autocrop(im, pad=30):
    """Crop to the model: bounding box of dark pixels (edge outlines), ignoring the
    axis compass in the bottom-right corner unless the model itself reaches it.
    The background is a gradient, so a background-colour diff does not work."""
    w, h = im.size
    box = _model_box(im)
    if box is None:
        return im
    l, t, r, b = box
    return im.crop((max(0, l - pad), max(0, t - pad), min(w, r + pad), min(h, b + pad)))


@_tool(READ)
async def screenshot(view: str = "current", views: list[str] = [], reframe: bool = False,  # noqa: B006
                     size: int = 1200, hide_planes: bool = True) -> list:
    """Capture the 3D viewer, cropped to the model and scaled to `size` px.

    view: 'current' (as the user sees it) or a named view: iso, iso2, top, bottom,
    +x, -x, +y, -y ('+x' = looking from the +X side). views=['iso','top','+x','+y']
    returns one labelled multi-view sheet. Named views reframe; the user's camera and
    the origin planes' show state are restored afterwards (hide_planes hides the origin
    planes during capture so the model fills the frame). reframe=True fits all in
    'current' and leaves the view fitted.
    """
    path = await _run("screenshot", _screenshot, view, list(views) or None, reframe, size, hide_planes)
    keep = os.path.join(tempfile.gettempdir(), f"catia_mcp_{time.strftime('%Y%m%d_%H%M%S')}.jpg")
    with contextlib.suppress(Exception):
        import shutil
        shutil.copy(path, keep)
    # image for clients that show images, plus a path for clients that only read text
    return [Image(path=path), f"Saved: {keep}"]


# ---------------------------------------------------------------- selection
def _selection() -> str:
    ed = _app().ActiveEditor
    sel = ed.Selection
    ms = _safe(lambda: ed.GetService("MeasurableService"), None)
    n = int(sel.Count)
    lines = [f"{n} selected"]
    for i in range(1, n + 1):
        it = sel.Item(i)
        t = _safe(lambda: it.Type)
        val = _safe(lambda: it.Value, None)
        line = f"  {i}: type={t} name={_safe(lambda: val.Name) if val is not None else '?'}"
        ref = _safe(lambda: it.Reference, None)
        if ms is not None and ref is not None and isinstance(t, str):
            try:
                if "Face" in t:
                    line += "\n       " + _fmt_topo(i, _face_data(ms, ref), "faces")
                elif "Edge" in t:
                    line += "\n       " + _fmt_topo(i, _edge_data(ms, ref), "edges")
            except Exception as e:
                line += f"\n       (geometry unavailable: {_com_msg(e)})"
        lines.append(line)
    if n:
        lines.append("In execute_python the same items are sel.Item(i).Reference (faces/edges) "
                     "or sel.Item(i).Value (features).")
    return "\n".join(lines)


@_tool(READ)
async def get_selection() -> str:
    """What the user selected in CATIA. Faces and edges come with their geometry (plane
    normal / cylinder radius and axis / line direction / circle radius, area or length,
    centre), so "fillet this edge" or "sketch on this face" can use exactly what was clicked."""
    return _notes() + await _run("get_selection", _selection)


# ---------------------------------------------------------------- topology (faces / edges)
_PLANE_VBS = r'''
Function N(x)
N = Replace(CStr(x), ",", ".")
End Function
Function P(r)
Dim m, a(8), s, i
Set m = CATIA.ActiveEditor.GetService("MeasurableService").GetMeasurable(r, 7)
m.GetPlane a
s = ""
For i = 0 To 8
If i > 0 Then s = s & ";"
s = s & N(a(i))
Next
P = s
End Function
'''

SIDES = {"+x": (1, 0, 0), "-x": (-1, 0, 0), "+y": (0, 1, 0), "-y": (0, -1, 0),
         "+z": (0, 0, 1), "-z": (0, 0, -1)}


def _unit(v):
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v] if n > 1e-12 else list(v)


def _r(v, k=3):
    return [round(x, k) + 0.0 for x in v]


def _topo_refs(part, target, kind):
    sel = _app().ActiveEditor.Selection
    obj = part.FindObjectByName(target) if isinstance(target, str) else target
    sel.Clear()
    sel.Add(obj)
    sel.Search(f"Topology.{kind},sel")
    refs = [sel.Item(i).Reference for i in range(1, sel.Count + 1)]
    sel.Clear()
    return refs


def _face_data(ms, fr):
    """Classify one face (types are NOT checked by GetMeasurable, so probe type-only calls)."""
    m = ms.GetMeasurable(fr, 10)
    d = {"type": "surface", "area": m.GetArea() * 1e6, "center": list(m.GetCOfG())}
    try:
        mc = ms.GetMeasurable(fr, 5)
        r = mc.GetRadius()
        d.update(type="cylinder", radius=r, axis=_unit(mc.GetAxis()))
        return d
    except Exception:
        pass
    try:
        d.update(type="cone", axis=_unit(ms.GetMeasurable(fr, 5).GetAxis()))
        return d
    except Exception:
        pass
    try:
        raw = _vbscript(_PLANE_VBS, "P", "vbscript", [fr])
        a = [float(x) for x in raw.split(";")]
        u, v = a[3:6], a[6:9]
        n = _unit([u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]])
        # sign is the surface parametrisation, not outward: normalise to the positive axis
        k = max(range(3), key=lambda i: abs(n[i]))
        if n[k] < 0:
            n = [-x for x in n]
        d.update(type="plane", normal=n)
        return d
    except Exception:
        pass
    try:
        d.update(type="sphere", radius=ms.GetMeasurable(fr, 9).GetRadius())
    except Exception:
        pass
    return d


def _edge_data(ms, er):
    d = {"type": "curve", "length": ms.GetMeasurable(er, 4).GetLength()}
    try:
        mc = ms.GetMeasurable(er, 2)
        d.update(type="circle", radius=mc.GetRadius(), center=list(mc.GetCenter()),
                 axis=_unit(mc.GetAxis()))
        return d
    except Exception:
        pass
    try:
        ml = ms.GetMeasurable(er, 6)
        d.update(type="line", direction=_unit(ml.GetDirection()), mid=list(ml.GetOrigin()))
    except Exception:
        pass
    return d


def _topo_data(part, target, kind):
    ms = _app().ActiveEditor.GetService("MeasurableService")
    refs = _topo_refs(part, target, "Face" if kind == "faces" else "Edge")
    fn = _face_data if kind == "faces" else _edge_data
    return refs, [fn(ms, r) for r in refs]


def _fmt_topo(i, d, kind):
    if kind == "faces":
        s = f"F{i:<3} {d['type']:8} area {d['area']:.3f} mm2  center {_r(d['center'])}"
        if "normal" in d:
            s += f"  normal ±{_r(d['normal'], 4)}"
        if "radius" in d:
            s += f"  r {round(d['radius'], 4)}"
        if "axis" in d:
            s += f"  axis {_r(d['axis'], 4)}"
        return s
    s = f"E{i:<3} {d['type']:7} length {d['length']:.3f}"
    if d["type"] == "circle":
        s += f"  r {round(d['radius'], 4)}  center {_r(d['center'])}  axis {_r(d['axis'], 4)}"
    elif d["type"] == "line":
        s += f"  dir {_r(d['direction'], 4)}  mid {_r(d['mid'])}"
    return s


def _topology(target: str, kind: str, limit: int) -> str:
    part = _need_part()
    if kind not in ("faces", "edges"):
        raise ToolError("kind must be 'faces' or 'edges'")
    if _safe(lambda: part.IsUpToDate(part), True) is False:
        raise ToolError("The part is not up to date; run update_part first.")
    refs, data = _topo_data(part, target, kind)
    lines = [f"{len(refs)} {kind} of {target} (index i = {kind}('{target}')[i-1] in execute_python)"]
    lines += [_fmt_topo(i, d, kind) for i, d in enumerate(data[:limit], 1)]
    if len(data) > limit:
        lines.append(f"... {len(data) - limit} more")
    if kind == "faces":
        lines.append("Plane normals are shown as an axis (±): the sign is not outward.")
    return "\n".join(lines)


@_tool(READ)
async def topology(target: str, kind: str = "faces", limit: int = 80) -> str:
    """List the faces or edges of a feature/body by name, classified and measured, so you
    can pick the right one for a fillet, chamfer, shell, hole or sketch support.
    Faces: plane (normal axis), cylinder (radius, axis), cone, sphere or surface, with area
    and centre (mm). Edges: line (direction, midpoint), circle (radius, centre, axis) or
    curve, with length. Index i is faces(target)[i-1] / edges(target)[i-1] in
    execute_python; pick_face / pick_edge there select by geometry instead of index."""
    return _notes() + await _run("topology", _topology, target, kind, limit)


def _dir(side):
    if isinstance(side, str):
        v = SIDES.get(side.lower())
        if v is None:
            raise ValueError(f"side must be one of {list(SIDES)} or a vector")
        return list(v)
    return _unit(list(side))


def _pick_face(part, target, side=None, kind=None, near=None):
    """Reference of the face of `target` that best matches: kind ('plane', 'cylinder', ...),
    side ('+z' etc. or vector: for planes, normal parallel to it, then the one furthest that
    way; other kinds: furthest that way), near (x, y, z: closest centre)."""
    refs, data = _topo_data(part, target, "faces")
    cand = [(r, d) for r, d in zip(refs, data) if kind is None or d["type"] == kind]
    if side is not None:
        v = _dir(side)
        par = [(r, d) for r, d in cand if d["type"] == "plane"
               and abs(sum(a * b for a, b in zip(d["normal"], v))) > 0.999]
        if kind in (None, "plane"):
            cand = par
        if not cand:
            raise ValueError(f"no {kind or 'plane'} face of {target} facing {side}")
        best = max(cand, key=lambda rd: sum(a * b for a, b in zip(rd[1]["center"], v)))
    elif near is not None:
        if not cand:
            raise ValueError(f"no {kind or ''} face on {target}")
        best = min(cand, key=lambda rd: math.dist(rd[1]["center"], near))
    else:
        if len(cand) != 1:
            raise ValueError(f"{len(cand)} candidate faces on {target}: give side= or near=")
        best = cand[0]
    print(f"pick_face -> {_fmt_topo(refs.index(best[0]) + 1, best[1], 'faces')}")
    return best[0]


def _pick_edge(part, target, kind=None, direction=None, near=None):
    """Reference of the edge of `target`: kind ('line', 'circle', 'curve'), direction
    (lines parallel to it), near (x, y, z: closest midpoint/centre)."""
    refs, data = _topo_data(part, target, "edges")
    cand = [(r, d) for r, d in zip(refs, data) if kind is None or d["type"] == kind]
    if direction is not None:
        v = _dir(direction)
        cand = [(r, d) for r, d in cand if d["type"] == "line"
                and abs(sum(a * b for a, b in zip(d["direction"], v))) > 0.999]
    if not cand:
        raise ValueError(f"no matching edge on {target}")
    if near is not None:
        def pos(d):
            return d.get("mid") or d.get("center") or [0.0, 0.0, 0.0]
        cand.sort(key=lambda rd: math.dist(pos(rd[1]), near))
    elif len(cand) > 1:
        raise ValueError(f"{len(cand)} candidate edges on {target}: give near= or direction=")
    best = cand[0]
    print(f"pick_edge -> {_fmt_topo(refs.index(best[0]) + 1, best[1], 'edges')}")
    return best[0]


# ---------------------------------------------------------------- design study
def _study(parameter: str, values: list, box: bool) -> str:
    part = _need_part(write=True)
    p = _resolve_param(part, parameter)
    if _safe(lambda: p.OptionalRelation, None) is not None:
        raise ToolError(f"{_short(p.Name)} is driven by a relation; study the parameter that drives it.")
    original = p.ValueAsString()
    rows = [f"Study of {_short(p.Name)} (original {original}); the original value is restored afterwards",
            "value | volume mm3 | area mm2 | mass kg | COG mm" + (" | X/Y/Z size mm" if box else "")]
    try:
        for v in values:
            try:
                _assign(p, v)
                part.Update()
                i = _inertia(part)
                row = f"{p.ValueAsString()} | {i['volume_mm3']} | {i['area_mm2']} | {i['mass_kg']} | {i['cog_mm']}"
                if box:
                    row += f" | {_safe(lambda: _xyz_box(part, part)['size'])}"
                rows.append(row)
            except Exception as e:
                rows.append(f"{v} | FAILED: {_com_msg(e)}")
    finally:
        p.ValuateFromString(original)
        try:
            part.Update()
            rows.append(f"restored {_short(p.Name)} = {p.ValueAsString()}, volume {_inertia(part)['volume_mm3']} mm3")
        except Exception as e:
            rows.append(f"RESTORE UPDATE FAILED: {_com_msg(e)} - check the part")
    return "\n".join(rows)


@_tool(WRITE)
async def study(parameter: str, values: StrList, box: bool = False) -> str:
    """What-if table: set `parameter` (name as in set_parameters) to each value, update,
    and record volume, area, mass and COG (box=True also the exact X/Y/Z size). Values
    that make the part fail are marked FAILED. The original value is always restored."""
    return _notes() + await _run("study", _reported, _study, parameter, values, box)


# ---------------------------------------------------------------- interference
def _paste_copy(part, body):
    sel = _app().ActiveEditor.Selection
    n0 = part.Bodies.Count
    sel.Clear(); sel.Add(body); sel.Copy(); sel.Clear()
    sel.Add(part); sel.Paste(); sel.Clear()
    if part.Bodies.Count != n0 + 1:
        raise ToolError(f"copying body {body.Name} failed")
    return part.Bodies.Item(part.Bodies.Count)


def _interference(body_a: str, body_b: str) -> str:
    part = _need_part(write=True)
    a, b = part.Bodies.Item(body_a), part.Bodies.Item(body_b)
    va, vb = _inertia(a)["volume_mm3"], _inertia(b)["volume_mm3"]
    iw = _safe(lambda: part.InWorkObject, None)
    ca = cb = None
    try:
        ca = _paste_copy(part, a)
        cb = _paste_copy(part, b)
        ca.Name, cb.Name = "MCP_TmpA", "MCP_TmpB"
        part.InWorkObject = ca
        op = part.ShapeFactory.AddNewIntersect(cb)
        try:
            part.UpdateObject(op)
            overlap = _inertia(ca)["volume_mm3"]
        except Exception:
            overlap = 0.0   # intersect of disjoint solids has no result
    finally:
        sel = _app().ActiveEditor.Selection
        for c in (ca, cb):
            if c is not None:
                with contextlib.suppress(Exception):
                    sel.Clear(); sel.Add(c); sel.Delete()
        sel.Clear()
        if iw is not None:
            with contextlib.suppress(Exception):
                part.InWorkObject = iw
        with contextlib.suppress(Exception):
            part.Update()
    left = [part.Bodies.Item(i).Name for i in range(1, part.Bodies.Count + 1)
            if part.Bodies.Item(i).Name.startswith("MCP_Tmp")]
    verdict = "INTERFERE" if overlap > 1e-6 else "no overlap"
    return (f"{body_a} ({va} mm3) vs {body_b} ({vb} mm3): {verdict}, overlap volume {round(overlap, 3)} mm3"
            + (f"\nWARNING: temporary bodies left: {left}" if left else ""))


@_tool(WRITE)
async def interference(body_a: str, body_b: str) -> str:
    """Overlap volume between two bodies of the active Part (e.g. a part and a tool or two
    solids). Works on temporary copies (copy/paste + Intersect), which are deleted again;
    the change report should show no net change. Touching faces give 0."""
    return _notes() + await _run("interference", _reported, _interference, body_a, body_b)


# ---------------------------------------------------------------- distance (crash-safe)
def _closest(m, p):
    d, x, y, z = m.DistanceMinToPoint(*[float(c) for c in p])
    return d, [x, y, z]


def _distance(a: str, b: str, iterations: int) -> str:
    """Minimum distance by alternating closest points, using only DistanceMinToPoint
    (MeasurableBetween.DistanceMinTo with an empty axis argument crashes 3DEXPERIENCE)."""
    part = _need_part()
    if _safe(lambda: part.IsUpToDate(part), True) is False:
        raise ToolError("The part is not up to date; run update_part first.")
    ms = _app().ActiveEditor.GetService("MeasurableService")
    oa, ob = part.FindObjectByName(a), part.FindObjectByName(b)
    ma = ms.GetMeasurable(part.CreateReferenceFromObject(oa), 1)
    mb = ms.GetMeasurable(part.CreateReferenceFromObject(ob), 1)
    starts = []
    for obj in (oa, ob):
        with contextlib.suppress(Exception):
            starts += list(_xyz_box(part, obj)["points"].values())
        with contextlib.suppress(Exception):
            starts.append(_inertia(obj)["cog_mm"])
    if not starts:
        raise ToolError("could not find start points (is the object empty?)")
    best = None
    for s in starts:
        _, q = _closest(mb, s)            # on B
        _, p = _closest(ma, q)            # on A
        d = math.dist(p, q)
        for _ in range(iterations):
            _, q2 = _closest(mb, p)
            _, p2 = _closest(ma, q2)
            d2 = math.dist(p2, q2)
            p, q = p2, q2
            if d - d2 < 1e-7:
                d = d2
                break
            d = d2
        if best is None or d < best[0]:
            best = (d, p, q)
    d, p, q = best
    lines = [f"Minimum distance {a} - {b}: {d:.4f} mm",
             f"  closest point on {a}: {_r(p)}",
             f"  closest point on {b}: {_r(q)}",
             f"  ({len(starts)} start points, alternating closest-point search)"]
    if d < 1e-3:
        lines.append("  They touch or intersect: use interference for the overlap volume.")
    return "\n".join(lines)


@_tool(READ)
async def distance(a: str, b: str, iterations: int = 60) -> str:
    """Minimum distance (clearance) between two elements by name (bodies, features,
    geometrical-set elements), with the closest point on each. Crash-safe: built only on
    the point-to-object measure, searched from the extreme points and COG of both, so
    concave shapes are handled in practice but not guaranteed. 0 means touching or
    overlapping (then use interference). It measures between surfaces: a body completely
    inside another reports the gap between their skins, so check interference too."""
    return _notes() + await _run("distance", _distance, a, b, iterations)


# ---------------------------------------------------------------- section
@_tool(WRITE)
async def section(plane: str = "xy", offset: float = 0.0, body: str = "") -> str:
    """Cross-section of a body (default main body) by the 'xy', 'yz' or 'zx' plane moved
    `offset` mm along its normal: section area (mm2) and outline length (mm). Uses
    temporary geometry that is deleted again; the change report should show no change."""
    code = f"section({body!r} or None, {plane!r}, {float(offset)!r})"
    return _notes() + await _run("section", _exec_python, code, False, True)


# ---------------------------------------------------------------- tree edits
def _tree_edit(action: str, names: list[str], new_name: str) -> str:
    part = _need_part(write=True)
    sel = _app().ActiveEditor.Selection
    out = []
    objs = [(n, part.FindObjectByName(n)) for n in names]
    if action == "rename":
        if len(objs) != 1 or not new_name:
            raise ToolError("rename takes exactly one name and new_name")
        objs[0][1].Name = new_name
        out.append(f"renamed {names[0]} -> {new_name}")
    elif action in ("inactivate", "activate"):
        for n, o in objs:
            (part.Inactivate if action == "inactivate" else part.Activate)(o)
            out.append(f"{action}d {n}")
    elif action == "delete":
        for n, o in objs:
            sel.Clear(); sel.Add(o); sel.Delete(); sel.Clear()
            out.append(f"deleted {n}")
    elif action in ("hide", "show"):
        for n, o in objs:
            sel.Clear(); sel.Add(o); sel.VisProperties.SetShow(1 if action == "hide" else 0); sel.Clear()
            out.append(f"{action} {n}")
    elif action == "color":
        rgb = [int(x) for x in new_name.replace(" ", "").split(",")]
        if len(rgb) != 3 or not all(0 <= c <= 255 for c in rgb):
            raise ToolError("color needs new_name='r,g,b' with 0..255 values")
        for n, o in objs:
            sel.Clear(); sel.Add(o); sel.VisProperties.SetRealColor(*rgb, 0)
            got = _safe(lambda: sel.VisProperties.GetRealColor(0, 0, 0), None)
            sel.Clear()
            out.append(f"color {n} = {tuple(rgb)}" + (f" (read back {tuple(got[1:4])})" if isinstance(got, tuple) else ""))
    elif action == "opacity":
        val = int(new_name)
        if not 0 <= val <= 255:
            raise ToolError("opacity needs new_name='0'..'255' (255 = opaque)")
        for n, o in objs:
            sel.Clear(); sel.Add(o); sel.VisProperties.SetRealOpacity(val, 0); sel.Clear()
            out.append(f"opacity {n} = {val}")
    else:
        raise ToolError("action must be rename, inactivate, activate, delete, hide, show, color or opacity")
    out.append(_update_and_check(part))
    return "\n".join(out)


@_tool(WRITE)
async def tree_edit(action: str, names: list[str], new_name: str = "") -> str:
    """Edit the tree by feature name: action 'rename' (one name + new_name), 'inactivate',
    'activate', 'delete', 'hide', 'show', 'color' (new_name='r,g,b') or 'opacity'
    (new_name='0'..'255'); several names allowed. Updates and reports the
    change. Take a checkpoint before deleting: rollback cannot restore deleted items.
    Note: a hidden body no longer counts in the part's volume/mass/COG."""
    return _notes() + await _run("tree_edit", _reported, _tree_edit, action, names, new_name)


# ---------------------------------------------------------------- 2D drawing (generated)
def _drawing(title: str, material: str, folder: str):
    try:
        import drawing2d
    except ImportError as e:
        raise ToolError(f"drawing needs matplotlib: pip install matplotlib ({e})") from e
    drawing2d.bind(sys.modules[__name__])
    part = _need_part()
    if _safe(lambda: part.IsUpToDate(part), True) is False:
        raise ToolError("The part is not up to date; run update_part first.")
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in part.Name)
    out = Path(folder) if folder else HERE / "drawings" / f"{safe}_{time.strftime('%Y%m%d_%H%M%S')}"
    stem, data, cyls, scale = drawing2d.run(str(out), title, material)
    from PIL import Image as PImage
    prev = f"{stem}_preview.jpg"
    im = PImage.open(f"{stem}.png").convert("RGB")
    im.thumbnail((1600, 1600))
    im.save(prev, quality=85)
    return stem, scale, len(data["edges"]), len(cyls), prev


@_tool(READ)
async def drawing(title: str = "", material: str = "", folder: str = "") -> list:
    """2D engineering drawing of the active Part, generated from its exact edges (CATIA's
    own drawing views cannot be linked from automation on this install): A3 sheet with
    front, top and left views (ISO first angle, scale chosen to fit), hidden edges dashed,
    cylinder silhouettes and fillet roundings, centre marks, overall and position
    dimensions, hole / counterbore / boss / slot callouts, corner and fillet radii, an iso
    picture and a title block (title, material). Writes SVG, PDF and PNG to `folder`
    (default drawings/<part>_<time>/ next to the server) and returns a preview. Best on
    prismatic, plate-like parts with holes along Z: check the drawing before use."""
    stem, scale, n_edges, n_cyl, prev = await _run("drawing", _drawing, title, material, folder)
    return [Image(path=prev),
            f"Drawing written: {stem}.pdf / .svg / .png (+ iso.jpg)\n"
            f"Scale {scale}:1, A3, ISO first angle; {n_edges} edges, {n_cyl} cylinders recognised."]


# ---------------------------------------------------------------- report
def _report(folder: str, density: float) -> str:
    import shutil
    part = _need_part(write=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in part.Name)
    out = Path(folder) if folder else HERE / "reports" / f"{safe}_{stamp}"
    out.mkdir(parents=True, exist_ok=True)
    health = _check_part()                           # also updates the part
    sheet = _screenshot("", ["iso", "top", "+x", "+y"], False, 1400, True)
    shutil.copy(sheet, out / "views.jpg")
    iso = _screenshot("iso", None, False, 1000, True)
    shutil.copy(iso, out / "iso.jpg")
    ine = _inertia(part)
    box = _safe(lambda: _xyz_box(part, part), None)
    md = [f"# {part.Name}", "", f"Report generated {time.strftime('%Y-%m-%d %H:%M')} from the live CATIA session "
          "(not saved data). Units: mm, kg.", "", "![iso](iso.jpg)", "", "## Views", "", "![views](views.jpg)", "",
          "## Mass properties", "", "| Property | Value |", "|---|---|",
          f"| Volume | {ine['volume_mm3']} mm³ |", f"| Surface area | {ine['area_mm2']} mm² |",
          f"| Mass (CATIA material) | {ine['mass_kg']} kg |",
          f"| Centre of gravity | {ine['cog_mm']} mm |"]
    if density:
        md.append(f"| Mass at {density:g} kg/m³ | {round(ine['volume_mm3'] * 1e-9 * density, 6)} kg |")
    if isinstance(box, dict):
        md += [f"| X/Y/Z size | {box['size']} mm |", f"| Box min / max | {box['min']} / {box['max']} mm |"]
    md += ["", "## Features", ""]
    for i in range(1, part.Bodies.Count + 1):
        b = part.Bodies.Item(i)
        md.append(f"### Body {b.Name}" + (" (main)" if b.Name == part.MainBody.Name else ""))
        md.append("")
        for j in range(1, b.Shapes.Count + 1):
            s = b.Shapes.Item(j)
            info = _safe(lambda s=s: _feature_info(s.Name), f"{_typename(s)} {s.Name}")
            keep = [ln for ln in info.splitlines()[1:]
                    if ln.split(":")[0] in ("Sketch", "First limit", "Second limit", "Bottom limit", "Type",
                                            "Diameter", "Radius", "Length1", "Angle", "Edges filleted",
                                            "Edges chamfered", "State")]
            md.append(f"- **{s.Name}** ({_typename(s)})" + (": " + "; ".join(keep) if keep else ""))
        md.append("")
    up = _user_params(part) or {}
    md += ["## Parameters and formulas", ""]
    md += [f"- {k} = {v}" for k, v in up.items()] or ["- no user parameters"]
    rel = part.Relations
    for i in range(1, rel.Count + 1):
        r = rel.Item(i)
        tgt = _safe(lambda r=r: _short(r.GetOutParameter(1).Name), "?")
        md.append(f"- formula {r.Name}: {tgt} = `{_safe(lambda r=r: r.Value)}`")
    md += ["", "## Health check", "", "```", health, "```", ""]
    (out / "report.md").write_text("\n".join(md), encoding="utf-8")
    return f"Report written: {(out / 'report.md').as_posix()} (+ iso.jpg, views.jpg)\n{health.splitlines()[0]}"


@_tool(WRITE)
async def report(folder: str = "", density: float = 0.0) -> str:
    """Write a shareable Markdown report of the active Part: iso image and a 4-view sheet,
    mass properties (density adds mass for that material), X/Y/Z size, every feature with
    its key definition, user parameters and formulas, and the health check. Default folder:
    reports/<part>_<time>/ next to the server. (Drawings and STEP export are not available
    from automation on this install.) Runs part.Update via the health check."""
    return _notes() + await _run("report", _report, folder, density)


# ---------------------------------------------------------------- part health check
def _check_part() -> str:
    part = _need_part(write=True)
    issues, notes = [], []
    try:
        part.Update()
    except Exception as e:
        issues.append(f"part.Update() fails: {_com_msg(e)}")
    used_sketches, bodies_in_bool = set(), set()
    main = part.MainBody.Name
    for i in range(1, part.Bodies.Count + 1):
        b = part.Bodies.Item(i)
        n_shapes = b.Shapes.Count
        if n_shapes == 0 and b.Sketches.Count == 0:
            issues.append(f"empty body: {b.Name}")
        if b.Name != main and not _safe(lambda b=b: b.InBooleanOperation, False) and n_shapes:
            notes.append(f"body {b.Name} is not combined into {main} (no Add/Remove/...): "
                         "it counts in the part volume as a separate solid")
        for j in range(1, n_shapes + 1):
            s = b.Shapes.Item(j)
            sk = _safe(lambda s=s: s.Sketch.Name, None)
            if sk:
                used_sketches.add(sk)
            if _safe(lambda s=s: part.IsUpToDate(s), True) is False:
                issues.append(f"FAILED / not up to date: {b.Name}/{s.Name} ({_typename(s)})")
            if _safe(lambda s=s: part.IsInactive(s), False):
                notes.append(f"inactive feature: {b.Name}/{s.Name}")
        for j in range(1, b.Sketches.Count + 1):
            sk = b.Sketches.Item(j)
            cs = sk.Constraints
            bad = [cs.Item(k).Name for k in range(1, cs.Count + 1)
                   if _safe(lambda k=k: int(cs.Item(k).Status), 0) not in (0,)]
            if bad:
                issues.append(f"sketch {sk.Name}: constraint problems {bad}")
    for i in range(1, part.Bodies.Count + 1):
        b = part.Bodies.Item(i)
        for j in range(1, b.Sketches.Count + 1):
            nm = b.Sketches.Item(j).Name
            if nm not in used_sketches:
                notes.append(f"sketch {b.Name}/{nm} is not used by any feature")
    for i in range(1, part.HybridBodies.Count + 1):
        h = part.HybridBodies.Item(i)
        if h.HybridShapes.Count == 0 and _safe(lambda h=h: h.HybridBodies.Count, 0) == 0:
            notes.append(f"empty geometrical set: {h.Name}")
        for j in range(1, h.HybridShapes.Count + 1):
            s = h.HybridShapes.Item(j)
            if _safe(lambda s=s: part.IsUpToDate(s), True) is False:
                issues.append(f"FAILED / not up to date: {h.Name}/{s.Name}")
    rel = part.Relations
    for i in range(1, rel.Count + 1):
        r = rel.Item(i)
        if _safe(lambda r=r: r.Activated, True) is False:
            issues.append(f"relation {r.Name} is inactive (value {_safe(lambda r=r: r.Value)!r})")
        elif not str(_safe(lambda r=r: r.Value, "x")).strip():
            issues.append(f"relation {r.Name} has an empty body")
    main_empty = part.MainBody.Shapes.Count == 0
    others = [part.Bodies.Item(i).Name for i in range(1, part.Bodies.Count + 1)
              if part.Bodies.Item(i).Name != main and part.Bodies.Item(i).Shapes.Count]
    if main_empty and others:
        # one body per component (assembly-like layout): an empty main body is intended
        issues[:] = [x for x in issues if x != f"empty body: {main}"]
        notes[:] = [x for x in notes if "is not combined into" not in x]
        notes.append(f"multi-body layout: main body {main} is empty, {len(others)} separate bodies {others}")
    else:
        try:
            v = _inertia(part.MainBody)["volume_mm3"]
            if v <= 0:
                issues.append(f"main body {main} has no volume")
        except Exception as e:
            issues.append(f"main body volume unavailable: {_com_msg(e)}")
    head = f"check_part {part.Name}: {len(issues)} problem(s), {len(notes)} note(s)"
    return "\n".join([head] + [f"PROBLEM: {x}" for x in issues] + [f"note: {x}" for x in notes]
                     + ([] if issues or notes else ["clean"]))


@_tool(WRITE)
async def check_part() -> str:
    """Health check of the active Part (runs part.Update first): failed or out-of-date
    features, broken sketch constraints, inactive or empty formulas, empty bodies, a main
    body with no volume (PROBLEMs); inactive features, sketches no feature uses, bodies
    never combined into the main body, empty geometrical sets (notes)."""
    return _notes() + await _run("check_part", _reported, _check_part)


# ---------------------------------------------------------------- windows
def _windows() -> str:
    app = _app()
    active = _safe(lambda: app.ActiveWindow.Caption, None)
    ws = app.Windows
    lines = [f"{ws.Count} windows"]
    for i in range(1, ws.Count + 1):
        c = _safe(lambda i=i: ws.Item(i).Caption)
        lines.append(f"  {i}: {c}{'   <- active' if c == active else ''}")
    return "\n".join(lines)


@_tool(READ)
async def windows() -> str:
    """List the open CATIA tabs (windows) and which one is active. Tools work on the
    active one; switch with activate_window."""
    return _notes() + await _run("windows", _windows)


def _activate(caption: str) -> str:
    app = _app()
    ws = app.Windows
    hits = [ws.Item(i) for i in range(1, ws.Count + 1)
            if caption.lower() in _safe(lambda i=i: ws.Item(i).Caption, "").lower()]
    if len(hits) != 1:
        names = [_safe(lambda w=w: w.Caption) for w in hits]
        raise ToolError(f"'{caption}' matches {len(hits)} windows{': ' + str(names) if names else ''}. "
                        "Use windows() for exact names.")
    hits[0].Activate()
    obj = _safe(lambda: app.ActiveEditor.ActiveObject, None)
    return (f"Active: {_safe(lambda: app.ActiveWindow.Caption)} "
            f"(object {_safe(lambda: obj.Name) if obj is not None else 'none'}, {_typename(obj) if obj is not None else ''})")


@_tool(READ)
async def activate_window(caption: str) -> str:
    """Bring the CATIA tab whose caption contains `caption` to the front, so the other
    tools work on it. Must match exactly one tab. (Closing tabs is not offered: CATIA's
    save prompt would block the session.)"""
    return _notes() + await _run("activate_window", _activate, caption)


# ---------------------------------------------------------------- feature inspector
_LIMIT_MODES = {0: "dimension", 1: "up to next", 2: "up to last (through all)", 3: "up to plane",
                4: "up to surface", 5: "up thru next", 6: "until"}
_HOLE_TYPES = {0: "simple", 1: "tapered", 2: "counterbored", 3: "countersunk", 4: "counterdrilled"}


def _limit_text(lim):
    mode = _safe(lambda: int(lim.LimitMode), None)
    s = _LIMIT_MODES.get(mode, str(mode))
    if mode == 0:
        s += f" {_safe(lambda: lim.Dimension.ValueAsString())}"
    el = _safe(lambda: lim.LimitingElement.DisplayName, None)
    if mode in (3, 4, 6) and el:
        s += f" ({el})"
    return s


def _feature_info(name: str) -> str:
    part = _need_part()
    f = part.FindObjectByName(name)
    t = _typename(f)
    lines = [f"{t} {name}"]
    parent = _safe(lambda: f.Parent.Parent.Name, None)
    if parent:
        lines.append(f"In: {parent}")
    flags = []
    if _safe(lambda: part.IsInactive(f), False):
        flags.append("INACTIVE")
    if _safe(lambda: part.IsUpToDate(f), True) is False:
        flags.append("NOT UP TO DATE")
    lines.append(f"State: {', '.join(flags) or 'active, up to date'}")
    sk = _safe(lambda: f.Sketch.Name, None)
    if sk:
        lines.append(f"Sketch: {sk}")
    for attr, label in (("FirstLimit", "First limit"), ("SecondLimit", "Second limit"),
                        ("BottomLimit", "Bottom limit")):
        lim = _safe(lambda attr=attr: getattr(f, attr), None)
        if lim is not None:
            lines.append(f"{label}: {_limit_text(lim)}")
    for attr, fmt in (("DirectionOrientation", lambda v: "regular" if int(v) == 0 else "inverse"),
                      ("IsSymmetric", bool), ("IsThin", bool),
                      ("Type", lambda v: _HOLE_TYPES.get(int(v), v) if t == "Hole" else v),
                      ("BottomType", lambda v: {0: "flat", 1: "V", 2: "trimmed"}.get(int(v), v)),
                      ("EdgePropagation", lambda v: {0: "minimal", 1: "tangency"}.get(int(v), v))):
        v = _safe(lambda attr=attr: getattr(f, attr), None)
        if v is not None and not hasattr(v, "_oleobj_"):
            lines.append(f"{attr}: {_safe(lambda v=v, fmt=fmt: fmt(v), v)}")
    for attr in ("Diameter", "Radius", "Length1", "Angle", "HeadDiameter", "HeadDepth"):
        v = _safe(lambda attr=attr: getattr(f, attr).ValueAsString(), None)
        if v is not None:
            lines.append(f"{attr}: {v}")
    for attr, label in (("ObjectsToFillet", "Edges filleted"), ("ElementsToChamfer", "Edges chamfered")):
        n = _safe(lambda attr=attr: getattr(f, attr).Count, None)
        if n is not None:
            lines.append(f"{label}: {n}")
    key = f"\\{name}\\"
    _, params = _all_params(part)
    own = [f"{_short(p.Name)} = {_safe(lambda p=p: p.ValueAsString())}" for p in params
           if key in p.Name and not p.Name.endswith(("\\Activity", "\\Mode"))]
    if own:
        lines.append("Parameters (settable with set_parameters):")
        lines += [f"  {x}" for x in own[:40]]
    try:
        vol = _inertia(f)["volume_mm3"] if t in ("Body",) else None
        if vol is not None:
            lines.append(f"Volume: {vol} mm3")
    except Exception:
        pass
    return "\n".join(lines)


@_tool(READ)
async def feature_info(name: str) -> str:
    """How one feature is defined: type, body, state (inactive / not up to date), its
    sketch, limits (dimension, up to next/last/plane...), direction, symmetric, hole type
    and bottom, diameter/radius/length, edge count for fillets/chamfers, and all its
    parameters (names ready for set_parameters)."""
    return _notes() + await _run("feature_info", _feature_info, name)


# ---------------------------------------------------------------- sketch inspector
_SKETCH_VBS = r'''
Function N(x)
N = Replace(CStr(x), ",", ".")
End Function
Function C2(p)
Dim c(1)
p.GetCoordinates c
C2 = N(c(0)) & "," & N(c(1))
End Function
Function S(sk)
Dim ge, i, e, t, out, ax(8), c(1), k
sk.GetAbsoluteAxisData ax
out = "AXIS"
For k = 0 To 8
out = out & ";" & N(ax(k))
Next
Set ge = sk.GeometricElements
For i = 1 To ge.Count
Set e = ge.Item(i)
t = TypeName(e)
out = out & vbLf & t & "|" & e.Name & "|"
On Error Resume Next
If t = "Point2D" Or t = "ControlPoint2D" Then
out = out & C2(e)
ElseIf t = "Line2D" Then
out = out & C2(e.StartPoint) & " -> " & C2(e.EndPoint)
ElseIf t = "Circle2D" Then
e.GetCenter c
out = out & "c " & N(c(0)) & "," & N(c(1)) & " r " & N(e.Radius)
End If
On Error GoTo 0
Next
S = out
End Function
'''

_CST_TYPES = {0: "reference", 1: "distance", 2: "on/coincidence", 3: "concentricity", 4: "tangency",
              5: "length", 6: "angle", 7: "planar angle", 8: "parallelism", 10: "horizontal",
              11: "perpendicular", 13: "vertical", 14: "radius", 15: "symmetry", 16: "midpoint",
              17: "equidistance", 18: "major radius", 19: "minor radius"}
_CST_STATUS = {0: "ok", 1: "NOT SATISFIED", 2: "WRONG ORIENTATION/SIDE", 3: "WRONG VALUE",
               4: "WRONG ELEMENT TYPE", 5: "BROKEN"}


def _sketch_info(name: str) -> str:
    part = _need_part()
    sk = part.FindObjectByName(name)
    if _typename(sk) != "Sketch":
        raise ToolError(f"'{name}' is a {_typename(sk)}, not a Sketch")
    lines = [f"Sketch {name}"]
    try:
        raw = _vbscript(_SKETCH_VBS, "S", "vbscript", [sk])
        rows = raw.split("\n")
        ax = [float(x) for x in rows[0].split(";")[1:]]
        lines.append(f"Absolute axis: origin {_r(ax[0:3])}  H {_r(ax[3:6], 4)}  V {_r(ax[6:9], 4)}")
        geo = [r.split("|") for r in rows[1:]]
        lines.append(f"Geometry ({len(geo)}):")
        for t, n, v in geo:
            if t in ("AxisSystem2D", "Axis2D") or n in ("AbsoluteAxis",):
                continue
            lines.append(f"  {t:14} {n:20} {v}")
    except Exception as e:
        lines.append(f"Geometry/axis unavailable: {_com_msg(e)}")
    cs = sk.Constraints
    lines.append(f"Constraints ({cs.Count}):")
    bad = 0
    for i in range(1, cs.Count + 1):
        c = cs.Item(i)
        t = _safe(lambda: int(c.Type), -1)
        st = _safe(lambda: int(c.Status), -1)
        val = ""
        if t in (1, 5, 6, 7, 14, 18, 19):
            val = f" = {_safe(lambda: c.Dimension.ValueAsString())}"
        if st not in (0, -1):
            bad += 1
        lines.append(f"  {c.Name:22} {_CST_TYPES.get(t, t)}{val}"
                     + ("" if st in (0, -1) else f"  [{_CST_STATUS.get(st, st)}]"))
    lines.append(f"Constraint problems: {bad or 'none'}")
    return "\n".join(lines)


@_tool(READ)
async def sketch_info(name: str) -> str:
    """Read a sketch: its absolute axis (origin and H/V directions in 3D, so you know where
    sketch coordinates land), every geometry element with coordinates (points, lines,
    circles), and every constraint with type, value and status (broken, not satisfied...)."""
    return _notes() + await _run("sketch_info", _sketch_info, name)


# ---------------------------------------------------------------- product structure
_POS_VBS = r'''
Function N(x)
N = Replace(CStr(x), ",", ".")
End Function
Function P(path)
Dim o, k, c(11), s, i
Set o = CATIA.ActiveEditor.GetService("PLMProductService").RootOccurrence
For Each k In Split(path, "/")
Set o = o.Occurrences.Item(CInt(k))
Next
o.Position.GetAbsComponents c
s = ""
For i = 0 To 11
If i > 0 Then s = s & ";"
s = s & N(c(i))
Next
P = s
End Function
'''

ATTRS = ("V_Name", "PLM_ExternalID", "V_description", "V_usage", "V_version", "V_maturity",
         "V_discipline", "V_isLastVersion", "C_created", "C_modified")


def _root_occ():
    try:
        return _app().ActiveEditor.GetService("PLMProductService").RootOccurrence
    except Exception as e:
        raise ToolError("The active editor has no product structure (PLMProductService). "
                        "Open a Physical Product.") from e


def _attr(o, name):
    return _safe(lambda: o.GetAttributeValue(name), None)


def _occ_at(path: str):
    o = _root_occ()
    done = []
    if path:
        for k in path.strip("/").split("/"):
            n = _safe(lambda: o.Occurrences.Count, 0)
            if not k.isdigit() or not 1 <= int(k) <= n:
                raise ToolError(f"No child '{k}' under [{'/'.join(done) or 'root'}] "
                                f"({n} children). Use product_tree for valid paths.")
            o = o.Occurrences.Item(int(k))
            done.append(k)
    return o


def _occ_ref(o, is_root):
    """VPMReference of an occurrence (root: PLMEntity; child: instance's reference)."""
    if is_root:
        return _safe(lambda: o.PLMEntity, None)
    inst = _safe(lambda: o.InstanceOccurrenceOf, None)
    return _safe(lambda: inst.ReferenceInstanceOf, None) if inst is not None else None


def _reps(o, ref):
    out = []
    ri = _safe(lambda: ref.RepInstances, None) if ref is not None else None
    if ri is not None:
        for i in range(1, _safe(lambda: ri.Count, 0) + 1):
            rr = _safe(lambda i=i: ri.Item(i).ReferenceInstanceOf, None)
            if rr is not None:
                out.append(f"{_attr(rr, 'V_Name')} [{_attr(rr, 'V_usage')}]")
    return out


def _position(path: str):
    """(component X, Y, Z axis directions [3x3], origin mm) of an occurrence, absolute
    (GetAbsComponents order); None for the root."""
    if not path:
        return None
    raw = _vbscript(_POS_VBS, "P", "vbscript", [path])
    c = [float(x) for x in raw.split(";")]
    rot = [[round(c[r * 3 + k], 6) for k in range(3)] for r in range(3)]
    return rot, [round(v, 3) for v in c[9:12]]


def _product_tree(depth: int, positions: bool, limit: int) -> str:
    root = _root_occ()
    lines, count = [], [0]

    def node(o, path, level):
        count[0] += 1
        if count[0] > limit:
            return
        is_root = path == ""
        ref = _occ_ref(o, is_root)
        inst = None if is_root else _safe(lambda: o.InstanceOccurrenceOf, None)
        name = _safe(lambda: inst.Name) if inst is not None else _safe(lambda: o.Name)
        rname = _attr(ref, "V_Name") if ref is not None else "?"
        kids = _safe(lambda: o.Occurrences.Count, 0)
        line = (f"{'  ' * level}[{path or 'root'}] {rname}"
                + (f"  (instance {name})" if not is_root else "")
                + f"  id={_attr(ref, 'PLM_ExternalID') if ref is not None else '?'}"
                + (f"  children={kids}" if kids else ""))
        lines.append(line)
        reps = _reps(o, ref)
        if reps:
            lines.append(f"{'  ' * level}    shapes: {', '.join(reps)}")
        if positions and not is_root:
            try:
                rot, org = _position(path)
                ident = rot == [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
                lines.append(f"{'  ' * level}    position: origin {org} mm"
                             + ("" if ident else f", axes X {rot[0]} Y {rot[1]} Z {rot[2]}"))
            except Exception as e:
                lines.append(f"{'  ' * level}    position: unavailable ({_com_msg(e)})")
        if level < depth:
            for i in range(1, kids + 1):
                node(o.Occurrences.Item(i), f"{path}/{i}".strip("/"), level + 1)

    node(root, "", 0)
    if count[0] > limit:
        lines.append(f"... stopped at {limit} nodes (raise limit or lower depth)")
    return "\n".join(lines)


@_tool(READ)
async def product_tree(depth: int = 10, positions: bool = True, limit: int = 300) -> str:
    """Product structure of the active editor (3DEXPERIENCE Physical Product): every
    component occurrence with its reference name, instance name, PLM id, child count,
    3D Shape representations and absolute position (origin mm, rotation if not identity).
    The [1/2] path of each node is what product_info takes.
    Position: origin, and when rotated the component's X/Y/Z axis directions in product
    coordinates (a part point p maps to x*X + y*Y + z*Z + origin; verified 2026-12-16 on a
    4-component product against CATIA's assembly COG, 0.02 mm)."""
    return _notes() + await _run("product_tree", _product_tree, depth, positions, limit)


def _product_info(path: str, attributes: list[str] | None) -> str:
    o = _occ_at(path)
    is_root = not path
    ref = _occ_ref(o, is_root)
    names = list(attributes or ATTRS)
    lines = [f"Node [{path or 'root'}]"]
    if ref is not None:
        lines.append("Reference: " + ", ".join(f"{a}={_attr(ref, a)!r}" for a in names))
    if not is_root:
        inst = _safe(lambda: o.InstanceOccurrenceOf, None)
        if inst is not None:
            lines.append("Instance: " + ", ".join(
                f"{a}={_attr(inst, a)!r}" for a in ("V_Name", "PLM_ExternalID", "V_description")))
        pos = _safe(lambda: _position(path), None)
        if pos:
            lines.append(f"Absolute position: origin {pos[1]} mm, axes X {pos[0][0]} Y {pos[0][1]} Z {pos[0][2]}")
    lines.append(f"Shapes: {_reps(o, ref) or 'none'}")
    kids = _safe(lambda: o.Occurrences.Count, 0)
    lines.append(f"Children: {kids}")
    return "\n".join(lines)


@_tool(READ)
async def product_info(path: str = "", attributes: list[str] = []) -> str:  # noqa: B006
    """Attributes of one product node: reference (V_Name, PLM_ExternalID, description,
    usage, version, maturity, ...), instance name, absolute position and shapes.
    path: '' for the root, '1' for its first child, '1/2' for that child's second child
    (as shown by product_tree). attributes: other attribute names to read."""
    return _notes() + await _run("product_info", _product_info, path, attributes)


# ---------------------------------------------------------------- components of a product
# Tested 2026-12-16 (R2026x) on a 4-component product: occurrence -> RepOccurrences(i)
# .RelatedRepInstance.ReferenceInstanceOf (VPMRepReference) .GetItem("Part") gives the
# component's Part; read calls, MeasurableService and Topology search work on it from the
# product editor, in the PART's own coordinates. InertiaService.GetInertiaElement(occurrence)
# gives volume/mass/COG in ASSEMBLY coordinates (root occurrence = whole product, sum of
# the components). ProductSessionService.Shape3Ds lists every 3D Shape in the SESSION,
# not per product, so it is not used here.
def _part_at(path: str):
    """(Part, VPMRepReference, occurrence) of the component at product path '1', '1/2'."""
    if not path:
        raise ToolError("Give a component path ('1', '1/2') from product_tree; the root is the "
                        "product itself (use product_measure for it).")
    o = _occ_at(path)
    reps = _safe(lambda: o.RepOccurrences, None)
    for i in range(1, int(_safe(lambda: reps.Count, 0)) + 1):
        rr = _safe(lambda i=i: reps.Item(i).RelatedRepInstance.ReferenceInstanceOf, None)
        p = _safe(lambda rr=rr: rr.GetItem("Part"), None) if rr is not None else None
        if p is not None:
            return p, rr, o
    kids = _safe(lambda: o.Occurrences.Count, 0)
    raise ToolError(f"Component [{path}] has no 3D Shape with a Part"
                    + (f" (it is a sub-assembly with {kids} children: give one of them, e.g. "
                       f"'{path}/1')." if kids else " (shape not loaded, or not a 3D Shape)."))


def _occ_inertia(o) -> dict:
    ie = _app().ActiveEditor.GetService("InertiaService").GetInertiaElement(o)
    return {"volume_mm3": round(ie.GetVolume() * 1e9, 3), "mass_kg": round(ie.GetMass(), 4),
            "cog_mm": [round(c * 1000, 3) for c in ie.GetCOGPosition()]}


def _focus(path: str) -> str:
    app = _app()
    if not path:
        _state.pop("focus", None)
        return "Focus cleared: the part tools work on the active tab's own Part again."
    root = _root_occ()
    part, rr, o = _part_at(path)
    _state["focus"] = {"path": path.strip("/"), "root": _safe(lambda: root.Name, None),
                       "window": _safe(lambda: app.ActiveWindow.Caption, None)}
    inst = _safe(lambda: o.InstanceOccurrenceOf, None)
    ref = _occ_ref(o, False)
    lines = [f"Focus: component [{path}] {_attr(ref, 'V_Name') if ref is not None else '?'} "
             f"(instance {_safe(lambda: inst.Name) if inst is not None else '?'})",
             f"  3D Shape: {_attr(rr, 'V_Name')}  id={_attr(rr, 'PLM_ExternalID')}",
             f"  Part: {part.Name}, {part.Bodies.Count} bodies"]
    pos = _safe(lambda: _position(path), None)
    if pos:
        lines.append(f"  position in the product: origin {pos[1]} mm, axes X {pos[0][0]} Y {pos[0][1]} "
                     f"Z {pos[0][2]} (part point p -> x*X + y*Y + z*Z + origin)")
    ine = _safe(lambda: _occ_inertia(o), None)
    if isinstance(ine, dict):
        lines.append(f"  in the product: volume {ine['volume_mm3']} mm3, mass {ine['mass_kg']} kg, "
                     f"COG {ine['cog_mm']} mm (assembly coordinates)")
    lines.append("Read tools now work on this Part while this product tab is active: describe_part, "
                 "parameters, feature_info, sketch_info, topology, measure, bounding_box, distance, "
                 "find. Their coordinates are the PART's own, not the product's. Tools that change "
                 "the model refuse here; to edit, open the shape on its own with "
                 f"platform_open(id='{_attr(rr, 'PLM_ExternalID')}', type='shape'). "
                 "focus_part('') clears.")
    return "\n".join(lines)


@_tool(READ)
async def focus_part(path: str = "") -> str:
    """Point the part tools at one component of the active product (3DEXPERIENCE Physical
    Product). path: as shown by product_tree ('1', '1/2'); '' clears the focus.
    While that product tab is active, describe_part, parameters, feature_info, sketch_info,
    topology, measure, bounding_box, distance and find work on the component's Part (in
    the part's own coordinates). Tools that change the model refuse; open the part on its
    own to edit it. Also reports the component's position and its mass/COG in the product."""
    return _notes() + await _run("focus_part", _focus, path)


def _product_measure(depth: int) -> str:
    root = _root_occ()
    tot = _occ_inertia(root)
    lines = [f"Product total: volume {tot['volume_mm3']} mm3, mass {tot['mass_kg']} kg, "
             f"COG {tot['cog_mm']} mm (assembly coordinates; hidden components may not count)"]
    acc = [0.0]

    def node(o, path, level):
        for i in range(1, int(_safe(lambda: o.Occurrences.Count, 0)) + 1):
            c = o.Occurrences.Item(i)
            p = f"{path}/{i}".strip("/")
            ref = _occ_ref(c, False)
            kids = int(_safe(lambda: c.Occurrences.Count, 0))
            try:
                m = _occ_inertia(c)
                txt = f"volume {m['volume_mm3']} mm3, mass {m['mass_kg']} kg, COG {m['cog_mm']} mm"
                if level == 1:
                    acc[0] += m["volume_mm3"]
            except Exception as e:
                txt = f"unavailable ({_com_msg(e)})"
            lines.append(f"{'  ' * level}[{p}] {_attr(ref, 'V_Name') if ref is not None else '?'}: {txt}"
                         + (f"  ({kids} children)" if kids else ""))
            if level < depth:
                node(c, p, level + 1)

    node(root, "", 1)
    diff = round(tot["volume_mm3"] - acc[0], 3)
    lines.append(f"Check: top-level components sum to {round(acc[0], 3)} mm3 "
                 + ("= total" if abs(diff) < 1e-3 * max(1.0, abs(tot['volume_mm3'])) else
                    f"(differs from total by {diff} mm3: hidden or unloaded components?)"))
    return "\n".join(lines)


@_tool(READ)
async def product_measure(depth: int = 1) -> str:
    """Mass properties of the active product: total volume, mass and COG, then the same for
    each component (assembly coordinates, from CATIA's own material densities), and a check
    that the components add up to the total. depth=2+ also lists sub-assembly children."""
    return _notes() + await _run("product_measure", _product_measure, depth)


# ---------------------------------------------------------------- BOM, connections, product box
# Tested 2026-12-16 (R2026x) on a 4-component product: BOM quantities and masses; product box
# = transformed part boxes within 0.005 mm (90 degree rotations). MATPLMService.GetMaterialCore
# fails for every support tried ('Impossible to retrieve the path to geometry'), so materials
# per part are not readable; GetMaterialsInSession works. EngConnections: Count 0 there.
ENG_TYPES = {0: "cylindrical", 1: "free", 2: "fix", 3: "planar", 4: "point-curve", 5: "point-surface",
             6: "prismatic", 7: "projection", 8: "revolute", 9: "roll-curve", 10: "rigid",
             11: "slide-curve", 12: "spherical", 13: "symmetry", 14: "universal", 15: "user-defined",
             16: "gear", 17: "rack", 18: "cable", 19: "screw"}
CST_MODES = {0: "driving", 1: "measured", 2: "controlled"}
CST_TYPES = {0: "angle line-line", 1: "angle line-plane", 2: "angle plane-plane", 3: "angle plane-plane-line",
             4: "coincidence axis-axis", 5: "coincidence line-line", 6: "coincidence line-plane",
             7: "coincidence plane-plane", 8: "coincidence point-curve", 9: "coincidence point-line",
             10: "coincidence point-plane", 11: "coincidence point-point", 12: "coincidence point-surface",
             13: "contact circle-cone", 14: "contact circle-sphere", 15: "contact cone-cone",
             16: "contact cylinder-cylinder", 17: "contact plane-cylinder", 18: "contact plane-plane",
             19: "contact plane-sphere", 20: "contact sphere-cone", 21: "contact sphere-sphere",
             22: "distance line-line", 23: "distance line-plane", 24: "distance plane-plane",
             25: "distance point-line", 26: "distance point-plane", 27: "distance point-point",
             28: "fix axis system", 29: "fix axis-axis", 30: "fix instance", 31: "fix instance-axis",
             32: "fix instance-instance", 33: "fix transfo axis", 34: "fix transfo axis-axis",
             35: "fix transfo instance", 36: "fix transfo instance-axis", 37: "fix transfo instance-instance",
             38: "length point-curve", 39: "parallelism line-line"}


def _walk_components(depth):
    """[(path, level, occurrence, reference, n_children)] depth-first."""
    out = []

    def node(o, path, level):
        for i in range(1, int(_safe(lambda: o.Occurrences.Count, 0)) + 1):
            c = o.Occurrences.Item(i)
            p = f"{path}/{i}".strip("/")
            kids = int(_safe(lambda: c.Occurrences.Count, 0))
            out.append((p, level, c, _occ_ref(c, False), kids))
            if level < depth and kids:
                node(c, p, level + 1)

    node(_root_occ(), "", 1)
    return out


# ---- bill of materials
def _product_bom(depth: int, mass: bool) -> str:
    rows, order = {}, []
    for p, level, c, ref, kids in _walk_components(depth):
        key = (_attr(ref, "PLM_ExternalID") or _attr(ref, "V_Name") or p) if ref is not None else p
        r = rows.get(key)
        if r is None:
            r = rows[key] = {"name": _attr(ref, "V_Name") if ref is not None else "?",
                             "id": key, "rev": _attr(ref, "revision") if ref is not None else "",
                             "kids": kids, "qty": 0, "occ": c, "path": p}
            order.append(key)
        r["qty"] += 1
    lines = [f"{len(order)} distinct references, {sum(r['qty'] for r in rows.values())} instances"
             + (" (sub-assemblies listed with their children counted per instance)" if any(r['kids'] for r in rows.values()) else "")]
    total = 0.0
    for key in order:
        r = rows[key]
        txt = f"{r['qty']:4} x {r['name']}  rev {r['rev']}  id={r['id']}" + (f"  [sub-assembly, {r['kids']} children]" if r["kids"] else "")
        if mass:
            ie = _safe(lambda r=r: _app().ActiveEditor.GetService("InertiaService").GetInertiaElement(r["occ"]), None)
            mk = _safe(lambda: float(ie.GetMass()), None) if ie is not None else None
            vm = _safe(lambda: float(ie.GetVolume()), None) if ie is not None else None
            if isinstance(mk, float):
                txt += f"  mass each {mk:.4f} kg, total {mk * r['qty']:.4f} kg"
                if isinstance(vm, float) and vm > 0 and not r["kids"]:
                    txt += f"  (density {mk / vm:.0f} kg/m3)"
                if not r["kids"]:
                    total += mk * r["qty"]
        lines.append(txt)
    if mass:
        root = _safe(lambda: _occ_inertia(_root_occ()), None)
        lines.append(f"Parts (no sub-assembly rows) sum to {total:.4f} kg; product total "
                     f"{root['mass_kg'] if isinstance(root, dict) else '?'} kg")
    mats = _safe(lambda: _app().GetSessionService("MATPLMService").GetMaterialsInSession(), None)
    names = []
    for i in range(1, int(_safe(lambda: mats.Count, 0)) + 1):
        m = mats.Item(i)
        names.append(f"{_safe(lambda: m.Name)} ({_attr(m, 'V_description') or 'no description'})")
    if names:
        lines.append("Materials loaded in the session (which part uses which is not readable through "
                     f"the API): {', '.join(names)}")
    return "\n".join(lines)


# ---- engineering connections
def _connections(path: str) -> str:
    o = _occ_at(path) if path else _root_occ()
    ref = _occ_ref(o, not path)
    try:
        ec = ref.GetItem("CATEngConnections")
    except Exception as e:
        raise ToolError(f"No engineering connections collection on [{path or 'root'}]: {_com_msg(e)}") from e
    n = int(_safe(lambda: ec.Count, 0))
    lines = [f"{n} engineering connection(s) on [{path or 'root'}] {_attr(ref, 'V_Name')}"]
    for i in range(1, n + 1):
        e = ec.Item(i)
        t = _safe(lambda: int(e.Type), None)
        act = _safe(lambda: e.Activity, "?")
        lines.append(f"  {_safe(lambda: e.Name)}: {ENG_TYPES.get(t, t)}  active={act}  impacted={_safe(lambda: e.GetNbImpacteds())}")
        acs = _safe(lambda: e.AssemblyConstraints, None)
        for j in range(1, int(_safe(lambda: acs.Count, 0)) + 1):
            a = acs.Item(j)
            at = _safe(lambda: int(a.Type), None)
            vals = []
            for k in range(1, int(_safe(lambda: a.GetNbValues(), 0)) + 1):
                vals.append(_safe(lambda k=k: a.GetValue(k)))
            lines.append(f"      {_safe(lambda: a.Name)}: {CST_TYPES.get(at, at)}  mode={CST_MODES.get(_safe(lambda: int(a.Mode)), '?')}"
                         + (f"  values={vals}" if vals else ""))
    return "\n".join(lines)


# ---- exact X/Y/Z box of the whole product
def _extreme(m, start, u):
    """Point of a measurable furthest along unit direction u (local coords): nearest point to a
    far probe, re-aimed once through the first hit (same idea as _xyz_box)."""
    aim = [s + _FAR * k for s, k in zip(start, u)]
    hit = None
    for _ in range(2):
        d, x, y, z = m.DistanceMinToPoint(*aim)
        hit = [x, y, z]
        aim = [h + _FAR * k for h, k in zip(hit, u)]
    return hit


def _product_box(depth: int) -> str:
    ed = _app().ActiveEditor
    ms = ed.GetService("MeasurableService")
    lo, hi, used, skipped = [math.inf] * 3, [-math.inf] * 3, 0, []
    for p, level, c, ref, kids in _walk_components(depth):
        if kids:
            continue
        try:
            part, rr, occ = _part_at(p)
            rot, org = _position(p)          # rot rows = component X, Y, Z axes in product coords
        except Exception as e:
            skipped.append(f"[{p}] {_com_msg(e)}")
            continue
        m = ms.GetMeasurable(part.CreateReferenceFromObject(part), 1)
        X, Y, Z = rot
        cog = _safe(lambda: [v for v in _inertia(part)["cog_mm"]], [0.0, 0.0, 0.0])
        for k in range(3):
            u = [X[k], Y[k], Z[k]]           # product axis k in part coordinates
            for sign in (1, -1):
                q = _extreme(m, cog, [sign * v for v in u])
                w = [X[j] * q[0] + Y[j] * q[1] + Z[j] * q[2] + org[j] for j in range(3)]
                lo[k], hi[k] = min(lo[k], w[k]), max(hi[k], w[k])
        used += 1
    if not used:
        raise ToolError("No component with a Part to measure. " + "; ".join(skipped[:5]))
    return (f"Product X/Y/Z box (mm, product coordinates) over {used} component(s): "
            f"min {[round(v, 3) for v in lo]}  max {[round(v, 3) for v in hi]}  "
            f"size {[round(h - l, 3) for l, h in zip(lo, hi)]}"
            + (f"\nSkipped: {skipped}" if skipped else ""))

@_tool(READ)
async def product_bom(depth: int = 10, mass: bool = True) -> str:
    """Bill of materials of the active product: each distinct reference with its total
    quantity in the tree (instances of sub-assemblies counted per instance), revision, PLM
    id, and with mass=True the mass of one instance, the line total and the density implied
    by CATIA's own mass. Ends with the parts' mass sum versus the product total, and the
    materials loaded in the session. depth limits how deep sub-assemblies are expanded."""
    return _notes() + await _run("product_bom", _product_bom, depth, mass)


@_tool(READ)
async def connections(path: str = "") -> str:
    """Engineering connections (3DEXPERIENCE assembly constraints) of the active product
    ('' = root) or of a sub-product by product_tree path: each connection's type (rigid,
    revolute, prismatic, ...), activity, number of impacted components, and its assembly
    constraints (type, mode, values). Read-only. Tested 2026-12-16 only on a product that has
    no connections (count 0); the per-connection details are untested."""
    return _notes() + await _run("connections", _connections, path)


@_tool(READ)
async def product_box(depth: int = 10) -> str:
    """Exact X/Y/Z bounding box (mm) of the whole active product in product coordinates:
    for every component the extreme points of its Part along each product axis (curved
    faces exact, any rotation), transformed by the component's position. Nothing is added
    to the model. Components without a loaded 3D Shape are listed as skipped."""
    return _notes() + await _run("product_box", _product_box, depth)


# ---------------------------------------------------------------- platform search / open
# Tested 2026-12-16 (R2026x). DatabaseSearch traps: the property can be read only ONCE per
# service proxy (a second read fails), so fetch the "Search" service fresh for every search;
# a search with no criteria or with a bare "*" fails; criteria are ANDed; results come in
# pages of 60; SortBy(attr, 1) is newest first but slows big result sets (6.6k hits: ~13 s).
SEARCH_TYPES = {"product": "VPMReference", "part": "VPMReference", "shape": "VPMRepReference",
                "3dshape": "VPMRepReference", "drawing": "Drawing"}
SEARCH_SORT = {"modified": "C_modified", "created": "C_created", "name": "V_Name", "": ""}
SEARCH_ATTRS = ("V_Name", "PLM_ExternalID", "revision", "V_maturity", "V_usage", "owner", "C_modified")
ID_PREFIX_TYPES = {"prd-": "VPMReference", "3sh-": "VPMRepReference", "drw-": "Drawing"}


def _epoch_date(v) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(v)))
    except (TypeError, ValueError):
        return str(v or "")


def _like(text: str) -> str:
    """Contains-match unless the caller already used wildcards."""
    text = text.strip()
    return text if ("*" in text or "?" in text) else f"*{text}*"


def _db_search(base: str, criteria: list, sort: str = "", page: int = 1):
    """Run one DatabaseSearch. criteria: [(attr, value, operator|None)]; operator None = easy
    criteria, else SearchOperator (0 EQ, 2 LIKE, ...). Returns (db, results of that page)."""
    if not criteria:
        raise ToolError("Give at least one criterion (name, id, mine or attributes): "
                        "the platform refuses a search without one.")
    ss = _app().GetSessionService("Search")
    db = ss.DatabaseSearch
    db.BaseType = base
    if any(op is not None for _, _, op in criteria):
        db.Mode = 1  # extended
        for a, v, op in criteria:
            db.AddExtendedCriteria(a, v, 2 if op is None and ("*" in v or "?" in v) else (op or 0))
    else:
        for a, v, _ in criteria:
            db.AddEasyCriteria(a, v)
    if sort:
        db.SortBy(sort, 0 if sort == "V_Name" else 1)
    ss.Search()
    pages = int(_safe(lambda: db.PageCount, 0) or 0)
    res = db.Results
    start = 0  # NextPage APPENDS to Results (page 2 -> 120 items): keep only the last page
    for _ in range(1, min(page, max(pages, 1))):
        start = int(res.Count)
        db.NextPage()
        res = db.Results
    return db, [res.Item(i) for i in range(start + 1, int(res.Count) + 1)]


def _entity_row(e) -> dict:
    d = {a: _attr(e, a) for a in SEARCH_ATTRS}
    d["type"] = _safe(lambda: e.GetCustomType(), "?")
    return d


def _fmt_row(i: int, d: dict) -> str:
    usage = f"/{d['V_usage']}" if d.get("V_usage") else ""
    return (f"{i:3}. {d['V_Name']}  rev {d['revision']}  [{d['V_maturity']}]  {d['type']}{usage}  "
            f"modified {_epoch_date(d['C_modified'])}  owner {d['owner']}  id={d['PLM_ExternalID']}")


def _search_base(type: str) -> str:
    t = (type or "product").strip()
    return SEARCH_TYPES.get(t.lower().replace(" ", ""), t)


def _platform_search(name: str, id: str, mine: bool, type: str, attributes: dict,
                     sort: str, page: int) -> str:
    base = _search_base(type)
    crit = []
    if name:
        crit.append(("V_Name", _like(name), None))
    if id:
        crit.append(("PLM_ExternalID", id.strip(), None))
    if mine:
        me = _app().GetSessionService("PnOService").Person.PersonID
        crit.append(("owner", me, None))
    for a, v in (attributes or {}).items():
        crit.append((a, v, None))
    if sort not in SEARCH_SORT:
        raise ToolError(f"sort must be one of {list(SEARCH_SORT)}")
    t0 = time.time()
    try:
        db, ents = _db_search(base, crit, SEARCH_SORT[sort], max(1, page))
        total, pages = int(db.SearchCount), int(db.PageCount)
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(f"Search failed ({_com_msg(e)}). Check the type ('{base}') and attribute "
                        "names; a bare '*' is refused, use some text with the wildcard.") from e
    rows = [_entity_row(e) for e in ents]
    _state["search"] = {"rows": rows, "entities": ents}
    head = (f"{total} hit(s) for {base} {[(a, v) for a, v, _ in crit]}"
            f"{', newest first' if sort == 'modified' else ''}: page {min(page, max(pages, 1))}/"
            f"{max(pages, 1)}, {len(rows)} shown, {time.time() - t0:.1f}s")
    if not rows:
        return head + "\nNothing found. Wildcards: '*' any text; name without '*' matches titles containing it."
    tail = ("\nOpen one with platform_open(row=N) (rows of this page) or platform_open(id=...)."
            + (f" More: page={page + 1}." if page < pages else ""))
    return head + "\n" + "\n".join(_fmt_row(i, d) for i, d in enumerate(rows, 1)) + tail


@_tool(ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True,
                       open_world_hint=True))
async def platform_search(name: str = "", id: str = "", mine: bool = False, type: str = "product",
                          attributes: StrMap = {}, sort: str = "modified",  # noqa: B006
                          page: int = 1) -> str:
    """Search the 3DEXPERIENCE platform database (read-only) for objects to open.

    name: title text; '*' and '?' are wildcards, text without them matches titles that
    contain it. id: PLM external id (e.g. 'prd-...'), wildcards allowed. mine=True: only
    objects you own. type: 'product' (Physical Products / 3D Parts, default), 'shape'
    (3D Shapes), 'drawing', or a raw PLM type name. attributes: extra attribute=value
    criteria (e.g. {"V_maturity": "RELEASED", "revision": "A.1"}). All criteria must match.
    sort: 'modified' (newest first, default), 'created', 'name' or '' (fastest; sorting
    thousands of hits takes 10+ s). page: 60 hits per page.
    Gives title, revision, maturity, type, modified date, owner and id per hit; open one
    with platform_open."""
    return _notes() + await _run("platform_search", _platform_search, name, id, mine, type,
                                 attributes, sort, page)


def _find_entity(id: str, name: str, row: int, type: str):
    """(entity, row dict) from the last search page, an exact id, or an exact title."""
    if row:
        last = _state.get("search")
        if not last or not 1 <= row <= len(last["rows"]):
            raise ToolError(f"No row {row} in the last platform_search page "
                            f"({len(last['rows']) if last else 0} rows). Search first.")
        return last["entities"][row - 1], last["rows"][row - 1]
    if id:
        bases = [_search_base(type)] if type else \
            [t for p, t in ID_PREFIX_TYPES.items() if id.lower().startswith(p)] or \
            ["VPMReference", "VPMRepReference", "Drawing"]
        crit = [("PLM_ExternalID", id.strip(), None)]
    elif name:
        bases = [_search_base(type or "product")]
        crit = [("V_Name", name.strip(), None)]
    else:
        raise ToolError("Give row (from platform_search), id or name.")
    hits = []
    for b in bases:
        try:
            _, ents = _db_search(b, crit)
        except Exception:
            continue
        hits += [(e, _entity_row(e)) for e in ents]
        if hits:
            break
    if len(hits) != 1:
        listing = "\n".join(_fmt_row(i, d) for i, (_, d) in enumerate(hits[:20], 1))
        raise ToolError(f"{len(hits)} objects match {crit[0][0]}={crit[0][1]!r}"
                        + (f" in {bases}" if not hits else ":\n" + listing + "\nUse platform_open(id=...)."))
    return hits[0]


def _platform_open(id: str, name: str, row: int, type: str, new_window: bool) -> str:
    app = _app()
    ent, d = _find_entity(id, name, row, type)
    svc = app.GetSessionService("PLMOpenService")
    n0 = int(_safe(lambda: app.Windows.Count, 0))
    t0 = time.time()
    try:
        (svc.PLMOpenInNewWindow if new_window else svc.PLMOpen)(ent)
    except Exception as e:
        err = _safe(lambda: svc.getLastError(), None)
        raise ToolError(f"PLMOpen failed for {d['V_Name']} ({d['PLM_ExternalID']}): {_com_msg(e)}"
                        + (f"; platform says {err}" if err else "")) from e
    dt = time.time() - t0
    obj = _safe(lambda: app.ActiveEditor.ActiveObject, None)
    kind = _typename(obj) if obj is not None else "none"
    if _tab_part() is not None:
        hint = "It is a Part: describe_part, measure and the modelling tools work on it."
    elif _safe(lambda: app.ActiveEditor.GetService("PLMProductService").RootOccurrence, None) is not None:
        hint = ("It is a product: product_tree for its components, product_measure for mass/COG, "
                "focus_part('<path>') to inspect one component with the part tools (read-only). "
                "To edit a component, platform_open its 3D Shape on its own.")
    else:
        hint = "Not a Part or a product structure; use catia_status to see what is active."
    return (f"Opened {d['V_Name']} rev {d['revision']} ({d['type']}, id={d['PLM_ExternalID']}) "
            f"in {dt:.1f}s. Windows {n0} -> {_safe(lambda: app.Windows.Count)}; active: "
            f"{_safe(lambda: app.ActiveWindow.Caption)} (object {_safe(lambda: obj.Name) if obj is not None else 'none'}, {kind}).\n"
            f"{hint}\nNothing was changed on the platform. Close the tab by hand when done "
            "(closing from automation blocks on CATIA's save prompt).")


@_tool(ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=False,
                       open_world_hint=True))
async def platform_open(row: int = 0, id: str = "", name: str = "", type: str = "",
                        new_window: bool = False) -> str:
    """Open a platform object in the CATIA session (loads it; nothing on the platform changes).

    row: a row of the last platform_search page (simplest). id: exact PLM external id.
    name: exact title (refused, with the list, if several objects or revisions share it).
    type: only needed with name/id for non-products ('shape', 'drawing'). new_window=True
    opens it in a new window instead of a tab. Big assemblies can take minutes to load.
    Then the other tools work on it: a 3D Part/Shape opens in Part Design, a product
    in the product editor (product_tree)."""
    return _notes() + await _run("platform_open", _platform_open, id, name, row, type, new_window)


# ---------------------------------------------------------------- recipes
RECIPES = {
    "helpers": '''Preloaded in execute_python (re-bound each call to the ACTIVE part):
part, ed, sel, sf (ShapeFactory), hsf (HybridShapeFactory), oe (OriginElements)
ref(o)               -> Reference (part.CreateReferenceFromObject)
find(name)           -> tree object by name
faces(obj|name)      -> list of face References (Topology.Face search)
edges(obj|name)      -> list of edge References
vol(o=None)          -> volume mm3 of part or body
delete(*objs|names)  -> delete from tree
rect_sketch(support, x0, y0, w, h, body=None, name=None) -> closed rectangle sketch
pick_face(target, side=None, kind=None, near=None) -> face Reference by geometry:
    pick_face("Pad.1", "+z")                  top planar face (normal ∥ Z, furthest +Z)
    pick_face("Pad.1", kind="cylinder", near=(20, 15, 5))
pick_edge(target, kind=None, direction=None, near=None) -> edge Reference:
    pick_edge("Pad.1", direction="+x", near=(20, 0, 20))   line edge along X near a point
    pick_edge("Hole.1", kind="circle", near=(20, 15, 0))
Both print what they picked. The topology tool lists all faces/edges first.
NOTE: faces(), edges(), pick_face(), pick_edge() use CATIA's selection internally and
CLEAR it: to read what the user selected, call get_selection BEFORE using them.
Self-checking modelling (see recipes('modelling')): sketch, pad, pocket, hole, fillet,
chamfer, fillet_face, rect_pattern, circ_pattern, mirror, revolve, shell, rib, sweep_cut,
work_body, axis_line; section(body, plane, offset) -> (area, outline).
Design intent (recipes('design_intent')): param, formula, param_rect, param_circle, dims.
Profiles (recipes('profiles')): rounded_rect, slot, sketch(arcs=...).
Surfaces (recipes('surfaces')): point, line, plane_offset, circle, extrude, revolve_surface,
loft_surface, fill, join, close_surface, thick_surface, loft_solid, gsd_set.''',

    "modelling": '''# PREFERRED way to model. Each call updates, checks the volume moved the right way,
# flips direction if the first try did nothing, and on failure DELETES the feature
# (part stays clean) and raises. Each prints e.g. "pocket P1: volume -500.000 mm3 (try 1)".
s = sketch("xy", polyline=[(0,0),(60,0),(60,40),(0,40)], name="Base_Sk")   # 'xy','yz','zx', plane ref or face ref
blk = pad(s, 20, name="Base")                     # pad(sk, length, second=0, symmetric=False)
top = pick_face("Base", "+z")                     # face reference by geometry
pad(sketch(top, polyline=[(40,10),(55,10),(55,30),(40,30)]), 5, name="Boss")
pocket(sketch(top, circles=[(10,10,4)]), 6, name="Pocket1")       # pocket(sk, depth, through=False, symmetric=False)
pocket(sketch("xy", circles=[(30,20,5)]), through=True)          # through all
hole(top, at=(10, 30, 20), diameter=6, depth=8, name="H1")        # at = world point ON the face; through=, v_bottom=
fillet([pick_edge("Base", direction="+z", near=(0,0,10))], 2)     # one or more edge refs
chamfer(pick_edge("Base", direction="+y", near=(60,20,0)), 2)    # length, angle=45
fillet_face("Base", "-z", 1)                     # every edge of the bottom face (rim)
hole(top, (25, 30, 20), 6, depth=12, kind="counterbored", head_diameter=11, head_depth=6)
hole(top, (35, 30, 20), 6, depth=12, kind="countersunk", head_diameter=12, head_angle=90)
# depth is measured from the face (head included). Sweeps (profile on a plane at the path start):
# rib(sketch(plane_offset("yz", 100), circles=[(0,0,3)]), sketch("xy", lines=[(100,0,160,0)]))
# sweep_cut(profile_sketch, path_sketch)          # removes material along the path
rect_pattern("Boss", 3, 15, "+x", 2, 20, "+y")   # n1, step1, dir1, n2, step2, dir2 (axes made for you)
circ_pattern("Pocket1", 6, axis="+z", center=(30, 20, 0))      # angle_step defaults to 360/count
mirror("yz")                                     # whole in-work body; features=[...] for only some
revolve("zx", [(20,0),(30,0),(30,5),(20,5)], axis=(0,0,10,0))  # shaft; cut=True groove; angle=90
shell(pick_face("Base", "+z"), 2)                # remove face(s), wall thickness inside
# Sketch coordinates on a face are the sketch's H,V: check with sketch_info(name) if unsure.''',

    "profiles": '''# Rounded profiles: dicts of lines + arcs for sketch(...)
pad(sketch("xy", **rounded_rect(0, 0, 40, 20, 5)), 10)        # x0, y0, w, h, corner r
pocket(sketch("xy", **slot(5, 10, 35, 10, 3)), through=True)   # arc centres (x1,y1)-(x2,y2), r; any angle
# own arcs: sketch("xy", lines=[...], arcs=[(cx, cy, r, start_deg, end_deg)])  (counter-clockwise)''',

    "surfaces": '''# Wireframe & surfaces (GSD). Each goes into set "Geometry" (set_name= to change), is
# updated and measured ("extrude E: area 800.000 mm2"); failures are deleted and raise.
l1 = line((0,0,0), (40,0,0), name="L1")            # points as (x,y,z) or objects/names
ex = extrude("L1", 20, "+z", name="Wall")          # curve/sketch along direction
c1 = circle((0,-50,0), 10, "xy")                   # centre, radius, support plane
p30 = plane_offset("xy", 30, name="P30")
c2 = circle((0,-50,30), 5, "P30")
lo = loft_surface([c1, c2]); f1 = fill(c1); f2 = fill(c2)
sh = join([lo, f1, f2], name="Closed")             # closed skin
b = part.Bodies.Add(); part.InWorkObject = b
close_surface("Closed")                            # -> solid (frustum), volume checked
thick_surface("Wall", 2)                           # surface -> 2 mm solid
revolve_surface(line((70,0,0), (70,0,20)), axis_line("+z", through=(60,0,0)), 360)
loft_solid([sketch("xy", circles=[(100,0,10)]), sketch("P30", circles=[(100,0,5)])])
# sketch() and plane args accept names of planes made here, e.g. sketch("P30", ...)''',

    "design_intent": '''# Drive dimensions from named user parameters (formulas are checked: a formula CATIA
# rejects, e.g. an unknown name, is removed and raises; a parameter can have one formula).
param("Width", 60); param("Height", 20)          # numbers -> length (mm); kind='angle'|'real'|'integer'|'boolean'|'string'
s = sketch("xy", polyline=[(0,0),(60,0),(60,40),(0,40)])
base = pad(s, 20, name="Base")
formula("Base\\\\FirstLimit\\\\Length", "Height")      # pad length now follows Height
param("Height", 35)                               # update an existing parameter
part.Update()
# or from outside code: set_parameters({"Height": 35}); feature_info("Base") shows parameter names
# Fully constrained sketches with named dimensions (resize/move later by parameter):
sk = param_rect("xy", 70, 5, 40, 20, name="Plate_Sk")    # dims Width, Height, PosX, PosY
plate = pad(sk, 8, name="Plate")
dims("Plate_Sk")                                         # -> {'Width': 'Plate_Sk\\\\Width\\\\Length', ...}
formula("Plate_Sk\\\\Width\\\\Length", "Width")              # width follows user parameter Width
c = param_circle("xy", 30, 15, 4, name="Bore_Sk")         # dims Radius, PosX, PosY (centre)
pocket(c, through=True, name="Bore")
# set_parameters({"Bore_Sk/Radius/Radius": 5, "Bore_Sk/PosX/Offset": 40})''',
# sketch(..., points=[(h,v)]) for hole centres, lines=[(h1,v1,h2,v2)], closed=False for open profiles.''',

    "sketch": '''# Sketch on a plane; PlaneXY H=X,V=Y; PlaneYZ H=Y,V=Z; PlaneZX H=Z,V=X
body = part.MainBody; part.InWorkObject = body
s = body.Sketches.Add(oe.PlaneXY); s.Name = "My_Sketch"
f = s.OpenEdition()
f.CreateLine(0, 0, 40, 0)                 # x1, y1, x2, y2
f.CreateClosedCircle(20, 20, 5)           # cx, cy, r
f.CreateCircle(0, 0, 5, 0, math.pi)       # arc: cx, cy, r, start, end (rad)
f.CreatePoint(10, 10)                     # e.g. hole position
s.CloseEdition(); part.UpdateObject(s)
# Constraint that drives geometry: length of a line (type 5)
# cs = s.Constraints.AddMonoEltCst(5, ref(line)); cs.Dimension.Value = 45.0
# Sketch on a face: body.Sketches.Add(faces("Pad.1")[i])  (pick by MeasurableService area/normal)''',

    "pad": '''s = rect_sketch(oe.PlaneXY, 0, 0, 40, 20, name="Base_Profile")
pad = sf.AddNewPad(s, 10.0)                # length along sketch normal
pad.SecondLimit.Dimension.Value = 5.0      # optional: other side
part.UpdateObject(pad); print(vol())''',

    "pocket": '''s = rect_sketch(oe.PlaneXY, 5, 5, 10, 10)
pk = sf.AddNewPocket(s, 10.0)
pk.DirectionOrientation = 1    # TRAP: on the wrong side it cuts nothing; check vol() before/after
# alternatives: pk.Reverse()  or  pk.IsSymmetric = True
part.UpdateObject(pk); print(vol())''',

    "hole": '''# From a sketch point (sketch on a plane/face at the hole position)
s = part.MainBody.Sketches.Add(oe.PlaneXY); f = s.OpenEdition(); f.CreatePoint(20, 10); s.CloseEdition()
h = sf.AddNewHoleFromSketch(s, 10.0); h.Diameter.Value = 6.0
part.UpdateObject(h)   # if vol() unchanged: h.Reverse(); part.UpdateObject(h)
# From a point on a face: sf.AddNewHoleFromPoint(x, y, z, face_ref, depth) -> try faces(feature) until update succeeds''',

    "shaft": '''s = part.MainBody.Sketches.Add(oe.PlaneYZ)      # H=Y, V=Z
f = s.OpenEdition()
axis = f.CreateLine(0, 0, 0, 30); s.CenterLine = axis
for a, b, c, d in ((0, 0, 10, 0), (10, 0, 10, 30), (10, 30, 0, 30)):
    f.CreateLine(a, b, c, d)
s.CloseEdition()
sh = sf.AddNewShaft(s); part.UpdateObject(sh)     # cylinder r10 h30
# Groove: same sketch pattern, sf.AddNewGroove(s)''',

    "fillet": '''e = edges("Pad.1")             # pick the edge(s) you need, check by measuring
fl = sf.AddNewSolidEdgeFilletWithConstantRadius(e[0], 1, 5.0)   # ref, propagation(1=tangency), radius
part.UpdateObject(fl)
# more edges in one fillet: list_api("ConstRadEdgeFillet") (not tested here)
# Chamfer: sf.AddNewChamfer(edge_ref, 0, 1, 0, 3.0, 45.0)  (propagation, mode length/angle, orientation, length, angle)''',

    "shell": '''# Shell: removed face + inner thickness + outer thickness
for fr in faces("Pad.1"):        # pick the face to remove; first that works here
    sh = None
    try:
        sh = sf.AddNewShell(fr, 2.0, 0.0); part.UpdateObject(sh); break
    except Exception:
        if sh is not None:
            delete(sh)              # failed feature must be deleted at once
# Thickness: sf.AddNewThickness(face_ref, 2.0)''',

    "pattern": '''# Direction lines in a construction set (patterns need line/axis references)
hb = part.HybridBodies.Add(); hb.Name = "Pattern_Dirs"
o = hsf.AddNewPointCoord(0, 0, 0); hb.AppendHybridShape(o)
def axis_line(x, y, z):
    ln = hsf.AddNewLinePtDir(o, hsf.AddNewDirectionByCoord(x, y, z), 0, 10, False)
    hb.AppendHybridShape(ln); return ln
lx, ly, lz = axis_line(1, 0, 0), axis_line(0, 1, 0), axis_line(0, 0, 1)
part.Update(); part.InWorkObject = part.MainBody
feat = find("Pocket.1")
# Rectangular: feature, n1, n2, step1, step2, 1, 1, dir1, dir2, True, True, 0.0
rp = sf.AddNewRectPattern(feat, 3, 2, 20.0, 20.0, 1, 1, ref(lx), ref(ly), True, True, 0.0)
# Circular: feature, 1, n, radial step, angle step, 1, 1, ref(axis), ref(axis), True, 0.0, True
# cp = sf.AddNewCircPattern(feat, 1, 4, 20.0, 90.0, 1, 1, ref(lz), ref(lz), True, 0.0, True)
part.UpdateObject(rp)
# Mirror of the current body: sf.AddNewMirror(ref(oe.PlaneZX))''',

    "booleans": '''# Model the tool shape in a new body, then combine into the target body:
tool = part.Bodies.Add(); tool.Name = "Tool"; part.InWorkObject = tool
# ... features in tool (they go to the in-work body) ...
part.InWorkObject = part.MainBody
op = sf.AddNewRemove(tool)      # or AddNewAdd / AddNewIntersect / AddNewAssemble
part.UpdateObject(op)
# Split by plane: sf.AddNewSplit(ref(plane), 0)''',

    "parameters": '''# Prefer the parameters / set_parameters tools. In code:
ps = part.Parameters
L = ps.CreateDimension("Base_Length", "LENGTH", 40.0)     # mm
n = ps.CreateInteger("Hole_Count", 4)
r = ps.CreateReal("Ratio", 0.5); b = ps.CreateBoolean("Has_Rib", True)
s = ps.CreateString("Material", "AL6061")
# Formula driving a feature dimension (use GetNameToUseInRelation for the name):
part.Relations.CreateFormula("F_PadLen", "", find("Pad.1").FirstLimit.Dimension,
                             ps.GetNameToUseInRelation(L) + " * 2")
part.Update()''',

    "gsd": '''hb = part.HybridBodies.Add(); hb.Name = "Construction"; part.InWorkObject = hb
p1 = hsf.AddNewPointCoord(10, 20, 30); hb.AppendHybridShape(p1)
p2 = hsf.AddNewPointCoord(0, 0, 0); hb.AppendHybridShape(p2)
pl = hsf.AddNewPlaneOffset(ref(oe.PlaneXY), 25.0, False); hb.AppendHybridShape(pl)
ln = hsf.AddNewLinePtPt(ref(p1), ref(p2)); hb.AppendHybridShape(ln)
part.Update()
# More (tested): AddNewCircleCtrRad, AddNewSpline, AddNewHelix, AddNewExtrude, AddNewLoft,
# AddNewIntersection, AddNewProject, AddNewHybridSplit, AddNewSymmetry - see tests/feature_map.py
# Sketch on the offset plane: part.MainBody.Sketches.Add(ref(pl))
# Hide: sel.Clear(); sel.Add(pl); sel.VisProperties.SetShow(1); sel.Clear()''',

    "measure": '''# Prefer the measure tool. In code (SI units!):
ie = ed.GetService("InertiaService").GetInertiaElement(part)   # or a body
ie.GetVolume()*1e9, ie.GetArea()*1e6, ie.GetMass(), [c*1000 for c in ie.GetCOGPosition()]
ms = ed.GetService("MeasurableService")
m = ms.GetMeasurable(faces("Pad.1")[0], 10); m.GetArea()*1e6      # face area mm2
m = ms.GetMeasurable(face_ref, 5); m.GetRadius()                    # cylinder radius, ALREADY mm
# Array outputs (GetOrigin, GetBoundingBox, GetPrincipalAxes) need run_vbscript.''',

    "platform": '''# Prefer platform_search / platform_open. Custom searches in code (tested R2026x):
ss = catia.GetSessionService("Search")      # fetch FRESH per search: DatabaseSearch reads once per proxy
db = ss.DatabaseSearch
db.BaseType = "VPMReference"                # products/3D Parts; "VPMRepReference" 3D Shapes; "Drawing"
db.AddEasyCriteria("V_Name", "*bracket*")   # ANDed; a bare "*" or no criteria fails
# extended: db.Mode = 1; db.AddExtendedCriteria("V_maturity", "RELEASED", 0)  # 0 EQ 1 NOT_EQ 2 LIKE 3 NOT_LIKE
db.SortBy("C_modified", 1)                  # 1 newest first (slow on thousands of hits), 0 ascending
ss.Search()
print(db.SearchCount, db.PageCount)         # 60 per page; db.NextPage() APPENDS to db.Results
e = db.Results.Item(1); e.GetAttributeValue("PLM_ExternalID")   # C_modified is epoch seconds
me = catia.GetSessionService("PnOService").Person.PersonID      # for owner criteria
catia.GetSessionService("PLMOpenService").PLMOpen(e)            # opens a tab; nothing saved''',

    "product": '''# Prefer product_tree / product_measure / focus_part. In code (tested R2026x):
root = ed.GetService("PLMProductService").RootOccurrence
occ = root.Occurrences.Item(1)                                   # component [1]
rr = occ.RepOccurrences.Item(1).RelatedRepInstance.ReferenceInstanceOf   # its 3D Shape (VPMRepReference)
p = rr.GetItem("Part")                                           # its Part (= component_part("1"))
ie = ed.GetService("InertiaService").GetInertiaElement(occ)      # assembly coordinates (root = whole product)
# Part-level measures (InertiaService on p, MeasurableService, faces()) are in the PART's coordinates.
# Position (product_tree): origin + component axes X, Y, Z: assembly = x*X + y*Y + z*Z + origin.
# ProductSessionService.Shape3Ds lists every 3D Shape in the SESSION, not per product.
# Instances.Add / PLMCreate("VPMReference") fail: products cannot be built through the API.''',

    "visuals": '''sel.Clear(); sel.Add(find("Pad.1"))
sel.VisProperties.SetRealColor(200, 60, 60, 0)    # r, g, b, inheritance
sel.VisProperties.SetRealOpacity(128, 0)
sel.VisProperties.SetShow(1)  # 1 = hide, 0 = show
sel.Clear()''',
}


@_tool(READ)
def recipes(topic: str = "") -> str:
    """Tested code snippets for execute_python (3DEXPERIENCE R2026x). Call with no topic for
    the list, then e.g. recipes('pocket'). Snippets use the preloaded helpers."""
    if not topic:
        return "Topics: " + ", ".join(RECIPES) + "\nAlso: list_api('<Interface>') for exact signatures."
    t = RECIPES.get(topic.lower())
    if t is None:
        raise ToolError(f"No recipe '{topic}'. Topics: {', '.join(RECIPES)}")
    return t


# ---------------------------------------------------------------- api lookup
def _tlb_dirs() -> list:
    """Folders holding CATIA's *.tlb files (runs on the COM thread)."""
    if "tlb_dirs" in _state:
        return _state["tlb_dirs"]
    cands = [TLB_ENV] if TLB_ENV else []
    if not cands:
        dll = _safe(lambda: _app().SystemService.Environ("CATDLLPath"), "") or ""
        cands = [p for p in str(dll).split(";") if p]
    dirs = [Path(p) for p in cands if Path(p).is_dir() and any(Path(p).glob("*.tlb"))]
    if not dirs:
        raise ToolError("No CATIA type libraries found: set CATIA_TLB_DIR to <install>\\win_b64\\code\\bin.")
    _state["tlb_dirs"] = dirs
    return dirs


def _list_api(interface: str, typelib: str | None, dirs: list) -> str:
    libs = [d / typelib for d in dirs if (d / typelib).exists()] if typelib else \
        sorted(p for d in dirs for p in d.glob("*.tlb"))
    out = []
    for lib in libs:
        try:
            tl = pythoncom.LoadTypeLib(str(lib))
        except Exception:
            continue
        for i in range(tl.GetTypeInfoCount()):
            name = tl.GetDocumentation(i)[0]
            if name.lower() != interface.lower():
                continue
            ti = tl.GetTypeInfo(i)
            ta = ti.GetTypeAttr()
            members = []
            for v in range(ta.cVars):  # enums
                vd = ti.GetVarDesc(v)
                members.append(f"{ti.GetNames(vd.memid)[0]} = {vd.value}")
            seen = set()
            for f in range(ta.cFuncs):
                fd = ti.GetFuncDesc(f)
                names = ti.GetNames(fd.memid)
                kind = {1: "method", 2: "get", 4: "put", 8: "putref"}.get(fd.invkind, "?")
                key = (names[0], kind)
                if key in seen or names[0] in _IUNKNOWN:
                    continue
                seen.add(key)
                members.append(f"{kind:6} {names[0]}({', '.join(names[1:])})")
            out.append(f"[{lib.name}] {name}\n  " + "\n  ".join(members))
    return "\n\n".join(out) or f"'{interface}' not found in {len(libs)} type libraries"


_IUNKNOWN = {
    "QueryInterface", "AddRef", "Release", "GetTypeInfoCount", "GetTypeInfo",
    "GetIDsOfNames", "Invoke", "GetImpl", "GetMetaObject", "SurChargeQI",
    "Destructor", "IsA", "IsAKindOf", "IsEqual", "IsNull", "ChangeComponentState",
}


@_tool(READ)
async def list_api(interface: str, typelib: str = "") -> str:
    """Look up an interface or enum in the installed CATIA type libraries.

    Returns its real methods/properties with argument names, or enum values.
    Example: list_api("Part"), list_api("CatCaptureFormat").
    """
    dirs = await _run("list_api", _tlb_dirs)
    return await asyncio.get_running_loop().run_in_executor(None, _list_api, interface, typelib, dirs)


# ---------------------------------------------------------------- resources
@mcp.resource("catia://feature-map", name="feature_map", mime_type="text/markdown",
              description="What works / fails in CATIA automation on this install (tested).")
def feature_map() -> str:
    return (HERE / "FEATURE_MAP.md").read_text(encoding="utf-8")


QUICK_START = """Quick start (any MCP client / model):
1. catia_status -> is CATIA running, which tab is active (windows / activate_window to switch).
   Nothing open yet? platform_search(name="bracket") then platform_open(row=1) loads it.
   A product is open? product_tree, product_bom, product_measure, product_box,
   focus_part('1') to inspect a component.
2. describe_part -> tree, volume, failed features. parameters -> named dimensions.
3. Before changing anything: checkpoint. After: check_part. Undo: rollback.
4. Change dimensions: set_parameters({"Pad.1\\\\FirstLimit\\\\Length": "45"}) (values as text, mm/deg).
5. Model: execute_python with the self-checking helpers; call recipes('modelling') first.
6. Look: screenshot(view='iso') or screenshot(views=['iso','top','+x','+y']); the reply also gives a file path.
7. Measure: measure, bounding_box, distance, interference, section. Document: report.
Every modifying tool ends with a change report: read it before the next step."""


@_tool(READ)
def guide() -> str:
    """START HERE if your client did not show the server instructions: how to use this
    CATIA server (workflow, safety rules, tool overview, known traps)."""
    return QUICK_START + "\n\nFull instructions:\n" + (mcp.instructions or "")


def _main():
    import argparse
    ap = argparse.ArgumentParser(description="MCP server for 3DEXPERIENCE CATIA (COM automation).")
    ap.add_argument("--read-only", action="store_true", help="only tools that do not change the model")
    ap.add_argument("--http", action="store_true", help="serve streamable HTTP at http://HOST:PORT/mcp")
    ap.add_argument("--sse", action="store_true", help="serve legacy SSE at http://HOST:PORT/sse")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1, this PC only)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--allow-remote", action="store_true",
                    help="allow a non-local --host in read-write mode (execute_python runs any code!)")
    a = ap.parse_args()
    local = a.host in ("127.0.0.1", "localhost", "::1")
    if (a.http or a.sse) and not local and not READ_ONLY and not a.allow_remote:
        sys.exit(f"Refusing to serve read-write tools on {a.host}: anyone who can reach it could run "
                 "code on this PC. Use --read-only, keep --host 127.0.0.1, or pass --allow-remote.")
    if a.http:
        print(f"catia-mcp: streamable HTTP on http://{a.host}:{a.port}/mcp", file=sys.stderr)
        mcp.run("streamable-http", host=a.host, port=a.port)
    elif a.sse:
        print(f"catia-mcp: SSE on http://{a.host}:{a.port}/sse", file=sys.stderr)
        mcp.run("sse", host=a.host, port=a.port)
    else:
        mcp.run()


if __name__ == "__main__":
    _main()
