"""Live checks for the crash-safe distance tool (only DistanceMinToPoint is used).

Needs 3DEXPERIENCE running. Creates ONE unsaved 3D Shape; close it by hand without saving.
Run:  python tests/test_distance.py
"""
import asyncio
import math
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import server  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail else ""))


def dist(r):
    return float(r.split("Minimum distance ")[1].split(": ")[1].split()[0])


BUILD = '''
def body(name, poly, h, z0=0.0):
    b = part.Bodies.Add(); b.Name = name; part.InWorkObject = b
    sup = "xy" if not z0 else plane_offset("xy", z0, name=name + "_pl")
    pad(sketch(sup, polyline=poly), h)
def cyl(name, cx, cy, r, h):
    b = part.Bodies.Add(); b.Name = name; part.InWorkObject = b
    pad(sketch("xy", circles=[(cx, cy, r)]), h)
body("T_A", [(0,0),(20,0),(20,20),(0,20)], 20)
body("T_B", [(27,0),(47,0),(47,20),(27,20)], 20)                 # 7 mm gap in X
cyl("T_Cyl", 60, 10, 5, 20)                                      # A to cylinder: 60-5-20 = 35
body("T_C", [(30,30),(40,40) if False else (40,30),(40,40),(30,40)], 10, z0=30)   # corner (30,30,30)
body("T_U", [(100,0),(160,0),(160,40),(140,40),(140,10),(120,10),(120,40),(100,40)], 10)  # U shape
body("T_D", [(128,25),(132,25),(132,30),(128,30)], 10)           # inside the U opening: 8 to the walls
body("T_E", [(47,0),(57,0),(57,20),(47,20)], 20)                 # touches T_B at x=47
cyl("T_P1", 200, 0, 5, 20); cyl("T_P2", 220, 0, 3, 20)           # parallel cylinders: 20-5-3 = 12
part.Update()
'''


async def main():
    server._vbscript('Function C()\nDim ns, ed\nSet ns = CATIA.GetSessionService("PLMNewService")\n'
                     'ns.PLMCreate "3DShape", ed\nC = 1\nEnd Function', "C", "vbscript")
    await server.execute_python(BUILD)

    cases = [("T_A", "T_B", 7.0, "parallel faces 7 mm apart"),
             ("T_A", "T_Cyl", 35.0, "box face to cylinder side"),
             ("T_A", "T_C", math.sqrt(3 * 10 ** 2), "corner (20,20,20) to corner (30,30,30) = 17.3205"),
             ("T_D", "T_U", 8.0, "block inside a U opening (concave) = 8 to the inner walls"),
             ("T_U", "T_D", 8.0, "same, arguments swapped"),
             ("T_P1", "T_P2", 12.0, "cylinder to cylinder (curved-curved) = 12"),
             ("T_B", "T_E", 0.0, "touching boxes = 0")]
    for a, b, expect, label in cases:
        r = await server.distance(a, b)
        d = dist(r)
        check(f"distance {label}", abs(d - expect) < 1e-3, f"{d:.4f} (expected {expect:.4f})")
        if expect == 0:
            check("touching -> hint to use interference", "use interference" in r)
    r = await server.distance("T_A", "T_C")
    check("closest points reported at the two corners", "[20.0, 20.0, 20.0]" in r and "[30.0, 30.0, 30.0]" in r, r)


asyncio.run(main())
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
print("Close the new test 3D Shape tab by hand without saving.")
