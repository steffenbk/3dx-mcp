"""Live checks for topology, pick_face/pick_edge and sketch_info.

Needs 3DEXPERIENCE running (any tab). Creates its OWN unsaved 3D Shape with
PLMCreate "3DShape" (nothing is saved; close the tab afterwards without saving).
Run:  python tests/test_topology.py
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


def tail(s, n=6):
    return "\n     ".join(str(s).strip().splitlines()[-n:])


BUILD = '''
s = rect_sketch(oe.PlaneXY, 0, 0, 40, 30, name="T_BlockSk")
pad = sf.AddNewPad(s, 20.0); pad.Name = "T_Block"; part.UpdateObject(pad)
hs = part.MainBody.Sketches.Add(oe.PlaneXY); f = hs.OpenEdition(); f.CreatePoint(20, 15); hs.CloseEdition()
h = sf.AddNewHoleFromSketch(hs, 10.0); h.Diameter.Value = 8.0; h.Name = "T_Hole"; part.UpdateObject(h)
if abs(vol() - 24000) < 1:
    h.Reverse(); part.UpdateObject(h)
part.Update()
print("built", vol())
'''


async def main():
    shape = server._vbscript('Function C()\nDim ns, ed\nSet ns = CATIA.GetSessionService("PLMNewService")\n'
                             'ns.PLMCreate "3DShape", ed\nC = ed.ActiveObject.Name\nEnd Function', "C", "vbscript")
    print("test shape:", shape)
    r = await server.execute_python(BUILD)
    check("build block + hole", "built" in r and "T_Hole" in r, tail(r, 3))

    t = await server.topology("T_Block")
    check("topology faces: 6 planes on block", t.count(" plane ") == 6, tail(t, 8))
    t = await server.topology("T_Hole")
    check("topology hole: cylinder r 4 axis Z", "cylinder" in t and "r 4.0" in t, tail(t, 4))
    t = await server.topology("T_Block", kind="edges")
    check("topology edges: 12 lines of length 40/30/20", t.count(" line ") == 12
          and "length 40.000" in t and "length 30.000" in t and "length 20.000" in t, tail(t, 4))
    t = await server.topology("T_Hole", kind="edges")
    check("topology hole edges: circle r 4", "circle" in t and "r 4.0" in t, tail(t, 3))

    r = await server.execute_python('fr = pick_face("T_Block", "+z")')
    check("pick_face +z = top (area 1200, z 20)", "area 1200.000" in r and "20.0]" in r, r.splitlines()[0])
    r = await server.execute_python('fr = pick_face("T_Block", "-z")')
    check("pick_face -z = bottom with hole (area < 1200, z 0)", "center [20.0, 15.0, 0.0]" in r
          and "area 1149" in r, r.splitlines()[0])
    r = await server.execute_python('fr = pick_face("T_Hole", kind="cylinder")')
    check("pick_face kind=cylinder", "cylinder" in r and "r 4.0" in r, r.splitlines()[0])
    try:
        await server.execute_python('fr = pick_face("T_Block")')
        check("pick_face ambiguous refused", False)
    except ToolError as e:
        check("pick_face ambiguous refused", "candidate faces" in str(e), str(e).splitlines()[-8][:100])

    v0 = float((await server.execute_python("print(vol())", report=False)).split()[0])
    r = await server.execute_python(
        'e = pick_edge("T_Block", direction="+x", near=(20, 0, 20))\n'
        'fl = sf.AddNewSolidEdgeFilletWithConstantRadius(e, 1, 3.0); fl.Name = "T_Fillet"\n'
        'part.UpdateObject(fl); part.Update(); print("vol", vol())')
    v1 = float(r.split("vol ")[1].split()[0])
    expect = (1 - math.pi / 4) * 3 ** 2 * 40
    check("pick_edge drives an exact fillet", abs((v0 - v1) - expect) < 0.01 and "mid [20.0, 0.0, 20.0]" in r,
          f"removed {v0 - v1:.3f}, expected {expect:.3f}; {r.splitlines()[0]}")

    s = await server.sketch_info("T_BlockSk")
    check("sketch_info axis on XY", "origin [0.0, 0.0, 0.0]  H [1.0, 0.0, 0.0]  V [0.0, 1.0, 0.0]" in s, tail(s, 12))
    check("sketch_info lines with coordinates", s.count("Line2D") == 4 and "40,0 -> 40,30" in s.replace(".0", ""))

    # constraint pattern proven in tests/feature_map.py: new sketch, line, then AddMonoEltCst
    await server.execute_python(
        'sk = part.MainBody.Sketches.Add(oe.PlaneYZ); sk.Name = "T_CstSk"; f2 = sk.OpenEdition()\n'
        'ln = f2.CreateLine(0, -150, 30, -150)\n'
        'c = sk.Constraints.AddMonoEltCst(5, ref(ln)); c.Dimension.Value = 45.0\n'
        'sk.CloseEdition(); part.UpdateObject(sk)')
    s = await server.sketch_info("T_CstSk")
    check("sketch_info constraint length = 45 and YZ axis", "length = 45mm" in s
          and "Constraint problems: none" in s and "H [0.0, 1.0, 0.0]  V [0.0, 0.0, 1.0]" in s, tail(s, 6))
    try:
        await server.sketch_info("T_Block")
        check("sketch_info on a non-sketch refused", False)
    except ToolError as e:
        check("sketch_info on a non-sketch refused", "not a Sketch" in str(e))


asyncio.run(main())
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
print("Close the test 3D Shape tab without saving.")
