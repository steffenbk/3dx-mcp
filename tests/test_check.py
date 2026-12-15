"""Live checks for check_part, windows and activate_window.

Needs 3DEXPERIENCE running. Creates TWO unsaved 3D Shapes; close them by hand without
saving (closing from automation blocks on CATIA's save prompt).
Run:  python tests/test_check.py
"""
import asyncio
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import server  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

results = []
NEW_SHAPE = ('Function C()\nDim ns, ed\nSet ns = CATIA.GetSessionService("PLMNewService")\n'
             'ns.PLMCreate "3DShape", ed\nC = ed.ActiveObject.Name\nEnd Function')


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail else ""))


async def run(code):
    return await server.execute_python(code)


MESSY = r'''
pad(sketch("xy", polyline=[(0,0),(40,0),(40,30),(0,30)]), 10, name="T_Base")
sketch("xy", circles=[(100, 100, 3)], name="T_Unused")                     # used by nothing
extra = pad(sketch("xy", polyline=[(50,0),(60,0),(60,10),(50,10)]), 5, name="T_Off")
part.Inactivate(extra)                                                      # inactive feature
b = part.Bodies.Add(); b.Name = "T_Loose"; part.InWorkObject = b            # never combined
pad(sketch("xy", polyline=[(0,50),(10,50),(10,60),(0,60)]), 5, name="T_LoosePad")
e = part.Bodies.Add(); e.Name = "T_Empty"                                   # empty body
h = part.HybridBodies.Add(); h.Name = "T_EmptySet"                          # empty set
part.InWorkObject = part.MainBody
param("T_P", 5)
part.Relations.CreateFormula("T_BadF", "", part.Parameters.Item("T_P"), "NoSuch * 2")  # dead formula, raw API
fl = sf.AddNewSolidEdgeFilletWithConstantRadius(pick_edge("T_Base", direction="+x", near=(20,0,10)), 1, 40.0)
fl.Name = "T_BadFillet"                                                     # impossible, raw API (no cleanup)
'''


async def main():
    w = await server.windows()
    check("windows lists tabs and marks the active one", "<- active" in w, w.splitlines()[0])

    a = server._vbscript(NEW_SHAPE, "C", "vbscript")
    b = server._vbscript(NEW_SHAPE, "C", "vbscript")
    print("test shapes:", a, b)
    try:
        await run(MESSY)
    except ToolError as e:
        print("messy build ended with (expected, failed fillet):", str(e).splitlines()[-12][:100])
    c = await server.check_part()
    print(c)
    for label, needle in (("failed fillet", "PROBLEM: FAILED / not up to date: PartBody/T_BadFillet"),
                          ("dead formula", "PROBLEM: relation T_BadF "),
                          ("empty body", "PROBLEM: empty body: T_Empty"),
                          ("inactive feature", "note: inactive feature: PartBody/T_Off"),
                          ("unused sketch", "note: sketch PartBody/T_Unused is not used"),
                          ("loose body", "note: body T_Loose is not combined"),
                          ("empty set", "note: empty geometrical set: T_EmptySet")):
        check(f"check_part finds {label}", needle in c)
    check("check_part does not flag the used sketches", "Sketch.1 is not used" not in c)

    r = await server.activate_window(a)
    check("activate_window switches to the other tab", a in r, r)
    try:
        await server.activate_window("3D Shape")
        check("ambiguous caption refused", False)
    except ToolError as e:
        check("ambiguous caption refused", "matches" in str(e), str(e)[:90])
    await run('pad(sketch("xy", polyline=[(0,0),(20,0),(20,20),(0,20)]), 5, name="T_Clean")')
    c = await server.check_part()
    check("clean part reports clean", "0 problem(s), 0 note(s)" in c and "clean" in c, c)
    r = await server.activate_window(b)
    check("switch back to the messy tab", b in r, r)


asyncio.run(main())
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
print("Close the two new test 3D Shape tabs by hand without saving.")
