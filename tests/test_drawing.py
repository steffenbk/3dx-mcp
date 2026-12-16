"""Live check of the `drawing` tool: builds the mounting plate in a new unsaved 3D Shape,
generates its drawing and checks every callout and key dimension in the SVG text.

Needs 3DEXPERIENCE running. Close the new 3D Shape tab afterwards without saving.
Run:  python tests/test_drawing.py
"""
import asyncio
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import server  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail else ""))


PLATE = '''
pad(sketch("xy", **rounded_rect(0, 0, 120, 80, 8)), 12, name="Plate")
top = pick_face("Plate", "+z")
pad(sketch(top, circles=[(60, 40, 20)]), 20, name="Boss")
pocket(sketch("xy", circles=[(60, 40, 10)]), through=True, name="Bore")
for i, (x, y) in enumerate(((12, 12), (108, 12), (108, 68), (12, 68)), 1):
    hole(pick_face("Plate", "+z"), (x, y, 12), 9, depth=12, through=True, kind="counterbored",
         head_diameter=15, head_depth=4, name=f"Hole{i}")
pocket(sketch("xy", **slot(25, 40, 35, 40, 4)), through=True, name="Slot")
fillet_face("Boss", "+z", 2, name="BossEdge")
'''


async def main():
    server._vbscript('Function C()\nDim ns, ed\nSet ns = CATIA.GetSessionService("PLMNewService")\n'
                     'ns.PLMCreate "3DShape", ed\nC = 1\nEnd Function', "C", "vbscript")
    await server.execute_python(PLATE)
    folder = os.path.join(tempfile.gettempdir(), "catia_mcp_drawing_test")
    out = await server.drawing(title="Mounting plate", material="Al 6082-T6", folder=folder)
    txt = next(x for x in out if isinstance(x, str))
    check("tool returns preview image + paths", hasattr(out[0], "path") and "Drawing written" in txt, txt)
    stem = txt.split("Drawing written: ")[1].split(".pdf")[0]
    for ext in ("pdf", "svg", "png"):
        check(f"{ext} written", os.path.getsize(f"{stem}.{ext}") > 5000)
    svg = open(f"{stem}.svg", encoding="utf-8").read()
    texts = set(t.strip() for t in re.findall(r">([^<>]+)</text>", svg))
    flat = " | ".join(sorted(texts))
    for want in ("4× Ø9 THRU", "CBORE Ø15 DEEP 4", "Ø40 BOSS", "Ø20 THRU", "SLOT 8 × 18 THRU",
                 "4× R8 corners", "Edge fillet R2", "FRONT VIEW", "TOP VIEW", "LEFT VIEW",
                 "Mounting plate", "Al 6082-T6"):
        check(f"callout/label '{want}'", any(want in t for t in texts))
    for want in ("120", "80", "32", "12", "108", "68", "60", "40", "25", "35"):
        check(f"dimension {want}", want in texts)
    check("scale 1:1 on A3", any("1:1" in t and "A3" in t for t in texts))
    print("texts:", flat[:600])


asyncio.run(main())
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
print("Close the new 3D Shape tab without saving.")
