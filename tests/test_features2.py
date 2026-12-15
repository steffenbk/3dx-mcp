"""Live checks: counterbored/countersunk holes, rib, sweep_cut, fillet_face.

Needs 3DEXPERIENCE running. Creates ONE unsaved 3D Shape; close it by hand without saving.
Run:  python tests/test_features2.py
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


def num(r, label):
    line = next(x for x in r.splitlines() if x.startswith(label))
    return float(line.split("volume ")[1].split()[0]), line


async def run(code):
    return await server.execute_python(code)


async def main():
    server._vbscript('Function C()\nDim ns, ed\nSet ns = CATIA.GetSessionService("PLMNewService")\n'
                     'ns.PLMCreate "3DShape", ed\nC = 1\nEnd Function', "C", "vbscript")
    await run('pad(sketch("xy", polyline=[(0,0),(80,0),(80,40),(0,40)]), 20, name="T_Blk")')

    r = await run('hole(pick_face("T_Blk", "+z"), (15, 20, 20), 6, depth=12, kind="counterbored", '
                  'head_diameter=11, head_depth=6, name="T_CB")')
    v, line = num(r, "hole")
    expect = PI * 5.5 ** 2 * 6 + PI * 3 ** 2 * 6     # head 6 deep, then 6 more of d6
    alt = PI * 5.5 ** 2 * 6 + PI * 3 ** 2 * 12       # if depth counts below the head
    check("counterbored d6/D11x6, depth 12", abs(-v - expect) < 0.01 or abs(-v - alt) < 0.01,
          f"{line}; expect {expect:.3f} (depth from top) or {alt:.3f} (below head)")

    r = await run('hole(pick_face("T_Blk", "+z"), (40, 20, 20), 6, depth=12, kind="countersunk", '
                  'head_diameter=12, head_angle=90, name="T_CS")')
    v, line = num(r, "hole")
    h = (12 - 6) / 2 / math.tan(math.radians(45))     # cone height 3
    cone = PI * h / 3 * (6 ** 2 + 6 * 3 + 3 ** 2)
    expect = cone + PI * 9 * (12 - h)
    alt = cone + PI * 9 * 12
    check("countersunk d6, D12 x 90 deg, depth 12", abs(-v - expect) < 0.01 or abs(-v - alt) < 0.01,
          f"{line}; expect {expect:.3f} (depth from top) or {alt:.3f}")

    # rib: circle r3 on a plane x=60 swept along a straight path in +y... path along X from x=60
    r = await run('pth = sketch("xy", lines=[(100, 0, 160, 0)], name="T_Path")\n'
                  'px = plane_offset("yz", 100, name="T_PX")\n'
                  'prof = sketch("T_PX", circles=[(0, 0, 3)], name="T_Prof")\n'
                  'rb = rib(prof, pth, name="T_Rib")')
    v, line = num(r, "rib")
    check("rib circle r3 along 60 mm = 1696.460", abs(v - PI * 9 * 60) < 0.01, line)

    r = await run('cpath = sketch("xy", lines=[(0, 20, 80, 20)], name="T_CPath")\n'
                  'p0 = plane_offset("yz", 0, name="T_P0")\n'
                  'cprof = sketch("T_P0", polyline=[(30, 18), (34, 18), (34, 22), (30, 22)], name="T_CProf")\n'
                  'sc = sweep_cut(cprof, "T_CPath2", name="T_Cut")'.replace('lines=[(0, 20, 80, 20)], name="T_CPath"',
                                                                            'lines=[(0, 32, 80, 32)], name="T_CPath2"'))
    v, line = num(r, "sweep_cut")
    check("sweep_cut 4 wide x 2 deep (upper half above the top) x 80 = -640", abs(v + 640) < 0.01, line)

    r = await run('ff = fillet_face("T_Blk", "-z", 1, name="T_FF")')
    v, line = num(r, "fillet T_FF")
    rim = (1 - PI / 4) * 1 * (2 * 80 + 2 * 40)
    check("fillet_face picks the 4 bottom edges", "fillet_face: 4 edges on the -z face" in r, r.splitlines()[0])
    check("fillet_face r1 on the bottom rim removes about (1-pi/4)*240 = 51.5", abs(-v - rim) < 0.5, f"{line}; rim {rim:.3f}")
    r = await run('ft = fillet_face("T_Blk", "+z", 0.5, name="T_FT")')
    check("fillet_face on the top also takes the hole/counterbore and channel rims",
          int(r.split("fillet_face: ")[1].split()[0]) > 4, r.splitlines()[0])

    c = await server.check_part()
    check("check_part: no problems", "0 problem(s)" in c, c)


asyncio.run(main())
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
print("Close the new test 3D Shape tab by hand without saving.")
