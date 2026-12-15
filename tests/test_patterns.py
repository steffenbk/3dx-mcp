"""Live checks for patterns, mirror, revolve, shell, param and formula helpers.

Needs 3DEXPERIENCE running. Creates TWO unsaved 3D Shapes (PLMCreate "3DShape");
close those tabs afterwards without saving.  Run:  python tests/test_patterns.py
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
NEW_SHAPE = ('Function C()\nDim ns, ed\nSet ns = CATIA.GetSessionService("PLMNewService")\n'
             'ns.PLMCreate "3DShape", ed\nC = 1\nEnd Function')


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail else ""))


def dv(r, label):
    line = next(x for x in r.splitlines() if x.startswith(label))
    return float(line.split("volume ")[1].split()[0]), line


async def run(code):
    return await server.execute_python(code)


async def main():
    # ---------------- shape A: patterns, mirror, revolve
    server._vbscript(NEW_SHAPE, "C", "vbscript")
    await run('pad(sketch("xy", polyline=[(0,0),(60,0),(60,40),(0,40)]), 10, name="T_Blk")')
    await run('pad(sketch("xy", polyline=[(2,2),(7,2),(7,7),(2,7)]), 15, name="T_Post")')  # 5x5 post, 5 above top
    b = await server.bounding_box("T_Post")
    check("post at x 2..7, y 2..7", "min [2.0, 2.0, 0.0]  max [7.0, 7.0, 15.0]" in b, b.splitlines()[1])

    r = await run('rect_pattern("T_Post", 3, 15, "+x", 2, 20, "+y", name="T_RP")')
    d, line = dv(r, "rect_pattern")
    check("rect_pattern 3x2 adds 5 posts above the block = +625", abs(d - 5 * 125) < 1e-3, line)
    b = await server.bounding_box()
    check("rect_pattern goes +x/+y (box max x 60, posts up to y 27)", "max [60.0, 40.0, 15.0]" in b, b.splitlines()[1])
    t = await server.topology("T_RP")
    tops = [ln for ln in t.splitlines() if "area 25.000" in ln and "15.0]" in ln]
    check("pattern copies' top faces centred at x 4.5/19.5/34.5, y 4.5/24.5",
          any("[34.5, 24.5, 15.0]" in ln for ln in tops) and any("[19.5, 4.5, 15.0]" in ln for ln in tops),
          "\n     ".join(tops))

    await run('pocket(sketch("xy", circles=[(50,20,2)]), through=True, name="T_Pin")')
    r = await run('circ_pattern("T_Pin", 4, axis="+z", center=(40,20,0), name="T_CP")')
    d, line = dv(r, "circ_pattern")
    check("circ_pattern 4 x r2 through 10 = -3 x 125.664", abs(d + 3 * math.pi * 4 * 10) < 1e-2, line)

    v = float((await run("print(vol())")).split()[0])
    r = await run('mirror("yz", name="T_Mir")')
    d, line = dv(r, "mirror")
    check("mirror whole body across YZ doubles the volume", abs(d - v) < 1e-2, f"{line}; before {v}")
    b = await server.bounding_box()
    check("mirror spans x -60..60", "min [-60.0, 0.0, 0.0]  max [60.0, 40.0, 15.0]" in b, b.splitlines()[1])

    r = await run('revolve("zx", [(20,0),(30,0),(30,5),(20,5)], axis=(0,0,10,0), name="T_Shaft")')
    d, line = dv(r, "shaft")
    check("shaft r5 x 10 = +785.398", abs(d - math.pi * 25 * 10) < 1e-2, line)
    r = await run('revolve("zx", [(24,3),(26,3),(26,6),(24,6)], axis=(0,0,10,0), cut=True, name="T_Groove")')
    d, line = dv(r, "groove")
    check("groove ring r3..5 x 2 = -100.531", abs(d + math.pi * (25 - 9) * 2) < 1e-2, line)
    r = await run('revolve("zx", [(40,0),(50,0),(50,5),(40,5)], axis=(0,0,10,0), angle=90, name="T_Quarter")')
    d, line = dv(r, "shaft")
    check("shaft angle=90 = quarter of r5 x 10 = +196.350", abs(d - math.pi * 25 * 10 / 4) < 1e-2, line)

    # ---------------- shape B: param, formula, shell
    server._vbscript(NEW_SHAPE, "C", "vbscript")
    await run('pad(sketch("xy", polyline=[(0,0),(40,0),(40,30),(0,30)]), 20, name="T_Box")')
    r = await run('param("BoxH", 25)\nformula("T_Box\\\\FirstLimit\\\\Length", "BoxH")\nprint("vol", vol())')
    check("param + formula drives pad to 25 -> 30000", "vol 30000.0" in r and "-> 25mm" in r, r.splitlines()[:3])
    r = await run('param("BoxH", 10)\npart.Update()\nprint("vol", vol())')
    check("changing the param updates the pad -> 12000", "vol 12000.0" in r, r.splitlines()[:2])
    r = await server.set_parameters({"BoxH": 20})
    check("set_parameters on the user param -> 24000", "24000" in r, r.splitlines()[-3:])
    r = await run('shell(pick_face("T_Box", "+z"), 2, name="T_Shell")')
    d, line = dv(r, "shell")
    check("shell 2 mm, top open: removes 36x26x18 = -16848", abs(d + 36 * 26 * 18) < 1e-2, line)
    try:
        await run('formula("T_Box\\\\SecondLimit\\\\Length", "NoSuchParam * 2")')
        check("formula with unknown name -> error", False)
    except ToolError as e:
        check("formula with unknown name -> error, removed", "not accepted" in str(e)
              or "already driven" in str(e), [x for x in str(e).splitlines() if "Error" in x][-1:])
    r = await run('print([part.Relations.Item(i).Name for i in range(1, part.Relations.Count + 1)])')
    check("only the good formula remains", r.startswith("['F_T_Box_FirstLimit_Length']"), r.splitlines()[0])
    try:
        await run('formula("T_Box\\\\FirstLimit\\\\Length", "BoxH * 2")')
        check("second formula on a driven parameter refused", False)
    except ToolError as e:
        check("second formula on a driven parameter refused", "already driven" in str(e))


asyncio.run(main())
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
print("Close the two test 3D Shape tabs without saving.")
