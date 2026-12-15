"""Live checks: parametric sketches, get_selection geometry, tree_edit colour/opacity.

Needs 3DEXPERIENCE running. Creates ONE unsaved 3D Shape; close it by hand without saving.
Run:  python tests/test_param.py
"""
import asyncio
import math
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import server  # noqa: E402

results = []
PI = math.pi


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail else ""))


def vol_of(r):
    return float(r.split("vol ")[1].split()[0])


async def run(code, report=True):
    return await server.execute_python(code, report=report)


async def main():
    server._vbscript('Function C()\nDim ns, ed\nSet ns = CATIA.GetSessionService("PLMNewService")\n'
                     'ns.PLMCreate "3DShape", ed\nC = 1\nEnd Function', "C", "vbscript")

    r = await run('sk = param_rect("xy", 10, 5, 40, 20, name="P_Sk")\npad(sk, 10, name="P_Pad")\nd = dims("P_Sk")\nprint("vol", vol())')
    check("param_rect 40x20 padded 10 = 8000", vol_of(r) == 8000.0, r.splitlines()[0])
    check("dims lists Width/Height/PosX/PosY parameters",
          all(k in r for k in ("P_Sk\\\\Width\\\\Length", "P_Sk\\\\Height\\\\Length", "P_Sk\\\\PosX\\\\Offset")),
          [x for x in r.splitlines() if x.startswith("dims")])

    r = await server.set_parameters({"P_Sk/Width/Length": 60})
    check("Width 40 -> 60 adds exactly 4000", "(+4000.000)" in r)
    b = await server.bounding_box("P_Pad")
    check("left edge stays at x=10, y from 5", "min [10.0, 5.0, 0.0]  max [70.0, 25.0, 10.0]" in b, b.splitlines()[1])
    r = await server.set_parameters({"P_Sk/PosX/Offset": 30, "P_Sk/PosY/Offset": 0})
    b = await server.bounding_box("P_Pad")
    check("PosX/PosY move the profile without resizing", "min [30.0, 0.0, 0.0]  max [90.0, 20.0, 10.0]" in b
          and "volume: unchanged" in r, b.splitlines()[1])

    r = await run('param("W", 50)\nformula("P_Sk\\\\Width\\\\Length", "W")\nprint("vol", vol())')
    check("formula Width = W (50) -> 10000", vol_of(r) == 10000.0, [x for x in r.splitlines() if "formula" in x])
    r = await run('param("W", 70)\npart.Update()\nprint("vol", vol())')
    check("changing W to 70 resizes -> 14000", vol_of(r) == 14000.0)

    r = await run('cb = part.Bodies.Add(); cb.Name = "P_CB"; part.InWorkObject = cb\n'
                  'ck = param_circle("xy", 150, 50, 10, name="C_Sk")\npad(ck, 5, name="C_Pad")\ndims("C_Sk")\nprint("vol", vol(cb))')
    check("param_circle r10 x 5 = 1570.796", abs(vol_of(r) - PI * 100 * 5) < 1e-3, r.splitlines()[0])
    r = await server.set_parameters({"C_Sk/Radius/Radius": 15})
    dvol = float(next(x for x in r.splitlines() if x.startswith("volume")).split("(")[1].split(")")[0])
    check("Radius 10 -> 15 adds pi*(225-100)*5 = 1963.495", abs(dvol - PI * 125 * 5) < 2e-3,
          [x for x in r.splitlines() if x.startswith("volume")])
    b = await server.bounding_box("C_Pad")
    check("circle centre stays at (150, 50)", "min [135.0, 35.0, 0.0]  max [165.0, 65.0, 5.0]" in b, b.splitlines()[1])
    s = await server.sketch_info("C_Sk")
    check("sketch_info shows the named dimensions, no problems", "Radius" in s and "PosX" in s
          and "Constraint problems: none" in s)

    # selection geometry (what the user would click)
    # pick_* use the selection internally, so pick first, then select
    await run('fr = pick_face("P_Pad", "+z"); er = pick_edge("C_Pad", kind="circle", near=(150,50,5))\n'
              'sel.Clear(); sel.Add(fr); sel.Add(er)', report=False)
    g = await server.get_selection()
    check("get_selection: face with area/normal", "plane" in g and "area 1400.000" in g and "normal" in g, g)
    check("get_selection: circular edge r15", "circle" in g and "r 15.0" in g)
    await run('sel.Clear()', report=False)

    r = await server.tree_edit("color", ["P_CB"], "200,60,60")
    check("tree_edit color reads back (200, 60, 60)", "read back (200, 60, 60)" in r, r.splitlines()[0])
    r = await server.tree_edit("opacity", ["P_CB"], "128")
    check("tree_edit opacity", "opacity P_CB = 128" in r and "volume: unchanged" in r)
    c = await server.check_part()
    check("check_part clean", "0 problem(s)" in c, c.splitlines()[0])

    import tempfile
    folder = os.path.join(tempfile.gettempdir(), "catia_mcp_report_test")
    r = await server.report(folder=folder, density=2700)
    md = open(os.path.join(folder, "report.md"), encoding="utf-8").read()
    check("report writes md + images with mass, box, features, formula",
          os.path.getsize(os.path.join(folder, "views.jpg")) > 10000 and "Mass at 2700 kg/m³" in md
          and "X/Y/Z size" in md and "**P_Pad** (Pad)" in md and "= `W`" in md, r.splitlines()[0])


asyncio.run(main())
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
print("Close the new test 3D Shape tab by hand without saving.")
