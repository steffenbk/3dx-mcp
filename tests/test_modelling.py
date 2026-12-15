"""Live checks for the self-checking modelling helpers and feature_info.

Needs 3DEXPERIENCE running. Creates its OWN unsaved 3D Shape (PLMCreate "3DShape");
close that tab afterwards without saving.  Run:  python tests/test_modelling.py
"""
import asyncio
import math
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import server  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail else ""))


def dv(r, label):
    """Volume change printed by a helper, e.g. 'pocket T_P: volume -500.000 mm3'."""
    line = next(x for x in r.splitlines() if x.startswith(label))
    return float(line.split("volume ")[1].split()[0]), line


async def run(code):
    return await server.execute_python(code)


async def main():
    server._vbscript('Function C()\nDim ns, ed\nSet ns = CATIA.GetSessionService("PLMNewService")\n'
                     'ns.PLMCreate "3DShape", ed\nC = 1\nEnd Function', "C", "vbscript")

    r = await run('blk = pad(sketch("xy", polyline=[(0,0),(60,0),(60,40),(0,40)], name="T_Sk"), 20, name="T_Blk")')
    d, line = dv(r, "pad")
    check("pad block 60x40x20 = +48000", abs(d - 48000) < 1e-3, line)

    r = await run('top = pick_face("T_Blk", "+z")\n'
                  'boss = pad(sketch(top, polyline=[(40,10),(55,10),(55,30),(40,30)]), 5, name="T_Boss")')
    d, line = dv(r, "pad")
    check("pad on top face adds 15x20x5 = +1500 (direction fixed if needed)", abs(d - 1500) < 1e-3, line)

    r = await run('pk = pocket(sketch(pick_face("T_Blk", "+z"), polyline=[(5,5),(15,5),(15,15),(5,15)]), 5, name="T_Pk")')
    d, line = dv(r, "pocket")
    check("pocket 10x10x5 on top face = -500", abs(d + 500) < 1e-3, line)

    r = await run('thru = pocket(sketch("xy", circles=[(30,20,5)]), through=True, name="T_Thru")')
    d, line = dv(r, "pocket")
    check("pocket through all, r5 x 20 = -1570.796", abs(d + math.pi * 25 * 20) < 1e-2, line)

    r = await run('h = hole(pick_face("T_Blk", "+z"), at=(10, 30, 20), diameter=6, depth=8, name="T_Hole")')
    d, line = dv(r, "hole")
    check("hole d6 depth 8 flat = -226.195", abs(d + math.pi * 9 * 8) < 1e-2, line)

    r = await run('es = [pick_edge("T_Blk", direction="+z", near=(0,0,10)), pick_edge("T_Blk", direction="+z", near=(0,40,10))]\n'
                  'fl = fillet(es, 2, name="T_Fil")')
    d, line = dv(r, "fillet")
    expect = 2 * (1 - math.pi / 4) * 4 * 20
    check("fillet 2 edges r2 = -34.336", abs(d + expect) < 1e-2, line)

    r = await run('ch = chamfer(pick_edge("T_Blk", direction="+y", near=(60, 20, 0)), 2, name="T_Ch")')
    d, line = dv(r, "chamfer")
    check("chamfer 2 mm x 45 deg on a 40 mm edge = -80", abs(d + 0.5 * 2 * 2 * 40) < 1e-2, line)

    # a sketch on the XY plane (block underside) makes the default pocket direction cut air
    r = await run('fp = pocket(sketch("xy", polyline=[(20,2),(25,2),(25,7),(20,7)]), 3, name="T_Flip")')
    d, line = dv(r, "pocket")
    check("pocket direction auto-flipped: -75 on try 2", abs(d + 75) < 1e-3 and "(try 2)" in line, line)

    # failure paths: the helper must delete the feature and leave the part updatable
    try:
        await run('bad = pocket(sketch("xy", polyline=[(200,200),(210,200),(210,210),(200,210)]), 5, name="T_BadPk")')
        check("pocket that cuts nothing -> error", False, "no error")
    except ToolError as e:
        s = str(e)
        check("pocket that cuts nothing -> error, deleted", "failed and was deleted" in s and "no effect" in s
              and "was kept" in s
              and "FAILED / NOT UP TO DATE" not in s, s.splitlines()[-9][:160])
    try:
        await run('bad = fillet(pick_edge("T_Blk", direction="+x", near=(30, 0, 20)), 50, name="T_BadFil")')
        check("impossible fillet -> error", False, "no error")
    except ToolError as e:
        s = str(e)
        check("impossible fillet -> error, deleted, part clean", "failed and was deleted" in s
              and "FAILED / NOT UP TO DATE" not in s, s.splitlines()[-9][:160])
    t = await server.find("T_Bad*")
    check("no failed features left in tree", t.startswith("0 found"), t)

    i = await server.feature_info("T_Thru")
    check("feature_info pocket: through all + sketch", "up to last (through all)" in i and "Sketch:" in i, i)
    i = await server.feature_info("T_Hole")
    check("feature_info hole: simple, flat, d6", "simple" in i and "flat" in i and "Diameter: 6mm" in i, i)
    i = await server.feature_info("T_Fil")
    check("feature_info fillet: r2, 2 edges", "Radius: 2mm" in i and "Edges filleted: 2" in i, i)
    i = await server.feature_info("T_Boss")
    check("feature_info pad: dimension 5mm + parameters", "dimension 5mm" in i and "T_Boss\\FirstLimit\\Length" in i, i)


asyncio.run(main())
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
print("Close the test 3D Shape tab without saving.")
