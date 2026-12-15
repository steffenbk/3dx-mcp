"""Live checks for profiles, study, interference, tree_edit, GSD helpers, density.

Needs 3DEXPERIENCE running. Creates ONE unsaved 3D Shape; close it by hand without saving.
Run:  python tests/test_wide.py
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
PI = math.pi


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail else ""))


def num(r, label, key):
    line = next(x for x in r.splitlines() if x.startswith(label))
    return float(line.split(key + " ")[1].split()[0]), line


async def run(code):
    return await server.execute_python(code)


async def main():
    server._vbscript('Function C()\nDim ns, ed\nSet ns = CATIA.GetSessionService("PLMNewService")\n'
                     'ns.PLMCreate "3DShape", ed\nC = 1\nEnd Function', "C", "vbscript")

    # ---- rounded profiles
    r = await run('pad(sketch("xy", **rounded_rect(0, 0, 40, 20, 5)), 10, name="T_RR")')
    v, line = num(r, "pad", "volume")
    check("rounded_rect 40x20 r5 x 10 = 7785.398", abs(v - (800 - (4 - PI) * 25) * 10) < 1e-2, line)
    r = await run('pad(sketch("xy", **slot(0, 40, 30, 40, 5)), 10, name="T_Slot")')
    v, line = num(r, "pad", "volume")
    check("slot length 30 r5 x 10 = 3785.398", abs(v - (300 + PI * 25) * 10) < 1e-2, line)
    r = await run('pad(sketch("xy", **slot(60, 0, 80, 20, 3)), 4, name="T_Slot45")')
    v, line = num(r, "pad", "volume")
    check("diagonal slot (45 deg) = (2*3*28.284 + pi*9) x 4", abs(v - (6 * math.hypot(20, 20) + PI * 9) * 4) < 1e-2, line)

    # ---- study
    s = await server.study("T_RR\\FirstLimit\\Length", [5, 20, "15mm"], box=True)
    rr = (800 - (4 - PI) * 25)
    other = (300 + PI * 25) * 10 + (6 * math.hypot(20, 20) + PI * 9) * 4
    ok = all(f"{round(rr * h + other, 3)}" in s for h in (5, 20, 15))
    check("study rows: volumes for 5 / 20 / 15 mm", ok, "\n     ".join(s.splitlines()[:6]))
    check("study restores 10mm", "restored PartBody\\T_RR\\FirstLimit\\Length = 10mm" in s
          and "X/Y/Z size" in s, [x for x in s.splitlines() if "restored" in x])

    # ---- interference (separate bodies)
    await run('a = part.Bodies.Add(); a.Name = "T_A"; part.InWorkObject = a\n'
              'pad(sketch("xy", polyline=[(100,0),(120,0),(120,20),(100,20)]), 20)\n'
              'b = part.Bodies.Add(); b.Name = "T_B"; part.InWorkObject = b\n'
              'pad(sketch("xy", polyline=[(110,10),(130,10),(130,30),(110,30)]), 20)\n'
              'c = part.Bodies.Add(); c.Name = "T_C"; part.InWorkObject = c\n'
              'pad(sketch("xy", polyline=[(200,0),(210,0),(210,10),(200,10)]), 10, name="T_CPad")')
    r = await server.interference("T_A", "T_B")
    check("interference A/B overlap 10x10x20 = 2000", "INTERFERE, overlap volume 2000.0" in r, r.splitlines()[0])
    check("interference leaves no temp bodies, no net change", "WARNING" not in r and "tree: unchanged" in r
          and "volume: unchanged" in r, "\n     ".join(r.splitlines()[-4:]))
    r = await server.interference("T_A", "T_C")
    check("interference A/C none", "no overlap, overlap volume 0" in r, r.splitlines()[0])

    # ---- density
    m = await server.measure("T_A", density=7850)
    check("measure density 7850: 8000 mm3 -> 0.0628 kg", "Mass at 7850 kg/m3: 0.0628 kg" in m,
          [x for x in m.splitlines() if "Mass at" in x])

    # ---- tree_edit
    r = await server.tree_edit("rename", ["T_C"], "T_C2")
    check("tree_edit rename", "renamed T_C -> T_C2" in r and "body T_C2" in r, r.splitlines()[0])
    r = await server.tree_edit("inactivate", ["T_CPad"])
    check("tree_edit inactivate a pad -> volume -1000", "(-1000.000)" in r, [x for x in r.splitlines() if "volume" in x])
    r = await server.tree_edit("activate", ["T_CPad"])
    check("tree_edit activate -> volume +1000", "(+1000.000)" in r)
    r = await server.tree_edit("hide", ["T_C2"])
    check("tree_edit hide: hidden body leaves the part volume (-1000)", "hide T_C2" in r and "(-1000.000)" in r)
    r = await server.tree_edit("show", ["T_C2"])
    check("tree_edit show: volume back (+1000)", "show T_C2" in r and "(+1000.000)" in r)
    r = await server.tree_edit("delete", ["T_C2"])
    check("tree_edit delete body", "deleted T_C2" in r and "tree removed" in r)

    # ---- GSD
    await run('part.InWorkObject = part.MainBody')
    r = await run('l1 = line((0,-100,0), (40,-100,0), name="T_L1")')
    v, line = num(r, "line", "length")
    check("line length 40", abs(v - 40) < 1e-3, line)
    r = await run('ex = extrude("T_L1", 20, "+z", name="T_Ex")')
    v, line = num(r, "extrude", "area")
    check("extrude 40 x 20 = area 800", abs(v - 800) < 1e-3, line)
    r = await run('c1 = circle((0,-150,0), 10, "xy", name="T_C1")')
    v, line = num(r, "circle", "length")
    check("circle r10 length 62.832", abs(v - 2 * PI * 10) < 1e-3, line)
    r = await run('f1 = fill("T_C1", name="T_F1")')
    v, line = num(r, "fill", "area")
    check("fill of circle r10 = area 314.159", abs(v - PI * 100) < 1e-2, line)
    r = await run('p30 = plane_offset("xy", 30, name="T_P30")\nc2 = circle((0,-150,30), 5, "T_P30", name="T_C2c")\n'
                  'f2 = fill("T_C2c", name="T_F2")\nlo = loft_surface(["T_C1", "T_C2c"], name="T_Lo")')
    v, line = num(r, "loft", "area")
    check("loft r10->r5 over 30: lateral area pi*15*slant", abs(v - PI * 15 * math.hypot(30, 5)) < 0.05, line)
    r = await run('ax = axis_line("+z", through=(60,-150,0))\n'
                  'gen = line((70,-150,0), (70,-150,20), name="T_Gen")\n'
                  'rv = revolve_surface("T_Gen", ax, 360, name="T_Rev")')
    v, line = num(r, "revolve", "area")
    check("revolve r10 x 20 = area 1256.637", abs(v - 2 * PI * 10 * 20) < 1e-2, line)
    r = await run('jn = join(["T_Lo", "T_F1", "T_F2"], name="T_Shell")\n'
                  'cb = part.Bodies.Add(); cb.Name = "T_Closed"; part.InWorkObject = cb\n'
                  'cs = close_surface("T_Shell", name="T_CS")')
    v, line = num(r, "close_surface", "volume")
    frustum = PI * 30 / 3 * (100 + 25 + 50)
    check("join loft + 2 caps, close_surface = frustum 5497.787", abs(v - frustum) < 0.05, line)
    r = await run('tb = part.Bodies.Add(); tb.Name = "T_Thick"; part.InWorkObject = tb\n'
                  'ts = thick_surface("T_Ex", 2, name="T_TS")')
    v, line = num(r, "thick_surface", "volume")
    check("thick_surface 800 mm2 x 2 = 1600", abs(v - 1600) < 1e-2, line)
    r = await run('lb = part.Bodies.Add(); lb.Name = "T_LoftB"; part.InWorkObject = lb\n'
                  's1 = sketch("xy", circles=[(300,0,10)])\n'
                  's2 = sketch("T_P30", circles=[(300,0,5)])\n'
                  'ls = loft_solid([s1, s2], name="T_LS")')
    v, line = num(r, "loft_solid", "volume")
    check("loft_solid circles r10 -> r5 over 30 = frustum", abs(v - frustum) < 0.05, line)

    # ---- section
    s = await server.section("xy", 5)
    a, line = num(s, "section", "area")
    rr, sl = 800 - (4 - PI) * 25, 300 + PI * 25
    check("section main body at z=5: rounded rect + slot = 1157.080", abs(a - (rr + sl)) < 0.01, line)
    o = float(line.split("outline ")[1].split()[0])
    per = 2 * 30 + 2 * 10 + 2 * PI * 5 + 2 * 30 + 2 * PI * 5
    check("section outline = both perimeters (202.832)", abs(o - per) < 0.01, f"{o:.3f} vs {per:.3f}")
    s = await server.section("xy", 15, body="T_LoftB")
    a, line = num(s, "section", "area")
    check("section of loft at z=15: pi*7.5^2 = 176.715", abs(a - PI * 7.5 ** 2) < 0.01, line)
    check("section leaves no temp items, no change", "tree: unchanged" in s and "volume: unchanged" in s,
          "\n     ".join(s.splitlines()[-4:]))
    s = await server.section("xy", 500)
    check("section outside the body = 0", "area 0.000" in s, s.splitlines()[0])

    c = await server.check_part()
    check("check_part after everything: no problems", "0 problem(s)" in c, c.splitlines()[0])


asyncio.run(main())
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
print("Close the new test 3D Shape tab by hand without saving.")
