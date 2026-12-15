"""Live checks for the v2 tools. Needs 3DEXPERIENCE open with the bracket Part.

Run:  python tests/test_tools.py
Everything it creates is removed again with rollback; the last check confirms the
part is back to its start volume, area, tree and parameter values.
"""
import asyncio
import os
import shutil
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import server  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail else ""))


def tail(s, n=8):
    return "\n     ".join(str(s).strip().splitlines()[-n:])


async def main():
    start = await server.describe_part()
    vol0 = start.split("'volume_mm3': ")[1].split(",")[0]

    c = await server.checkpoint("t")
    p = await server.parameters("Bracket_Pad")
    check("parameters filter", "Bracket_Pad\\FirstLimit\\Length = 40mm" in p, tail(p, 4))

    try:
        await server.set_parameters({"Length": 1})
        check("ambiguous name refused", False)
    except ToolError as e:
        check("ambiguous name refused", "ambiguous" in str(e), str(e)[:120])

    c = await server.checkpoint("t")
    check("checkpoint", "Checkpoint 't'" in c, c)

    r = await server.set_parameters({"Bracket_Pad\\FirstLimit\\Length": 45})
    check("set_parameters number -> volume changes", "40mm -> 45mm" in r and "modified=yes" in r, tail(r, 6))

    r = await server.set_parameters({"Base_Holes\\FirstLimit\\Depth": "12mm"})
    check("set_parameters string with unit", "-> 12mm" in r, tail(r, 3))

    # helpers + recipes: parameters/formula, gsd, pattern, pad in new body
    code = server.RECIPES["parameters"] + "\n" + server.RECIPES["gsd"].split("# Sketch on")[0]
    code = code.replace('find("Pad.1")', 'find("Bracket_Pad")')
    r = await server.execute_python(code)
    check("recipes parameters + gsd run", "modified=yes" in r and "Construction" in r, tail(r, 6))

    r = await server.execute_python(
        "b = part.Bodies.Add(); b.Name = 'T_Box'; part.InWorkObject = b\n"
        "s = rect_sketch(oe.PlaneXY, 200, 0, 10, 10)\n"
        "pd = sf.AddNewPad(s, 10.0); pd.Name = 'T_BoxPad'; part.UpdateObject(pd); print(vol(b))")
    check("helpers rect_sketch/vol in new body", "1000" in r, tail(r, 3))

    pat = server.RECIPES["pattern"].replace('find("Pocket.1")', 'find("T_BoxPad")')
    pat = pat.replace("part.InWorkObject = part.MainBody", "part.InWorkObject = b")
    r = await server.execute_python(pat + "\nprint('pattern body vol', vol(b))")
    check("recipe pattern: 6 boxes = 6000", "pattern body vol 6000" in r, tail(r, 6))

    # failed feature: 50 mm fillet on a 10 mm box edge cannot compute -> reported
    try:
        rep = await server.execute_python(
            "fl = sf.AddNewSolidEdgeFilletWithConstantRadius(edges('T_BoxPad')[0], 1, 50.0)\n"
            "fl.Name = 'T_BadFillet'\npart.Update()")
    except ToolError as e:
        rep = str(e)
    check("failed feature flagged in report", "FAILED / NOT UP TO DATE" in rep and "T_BadFillet" in rep, tail(rep, 3))
    u = await server.update_part(delete_failed=True)
    check("update_part deletes failed feature", "Deleted:" in u and "T_BadFillet" in u and "FAILED" not in u.split("change report")[1], tail(u, 8))

    # exact X/Y/Z box: a cylinder r=10 at (300, 7) padded 5 mm, far off the part's COG
    await server.execute_python(
        "cb = part.Bodies.Add(); cb.Name = 'T_Cyl'; part.InWorkObject = cb\n"
        "s = cb.Sketches.Add(oe.PlaneXY); f = s.OpenEdition(); f.CreateClosedCircle(300, 7, 10)\n"
        "s.CloseEdition(); cp = sf.AddNewPad(s, 5.0); part.UpdateObject(cp)")
    try:
        await server.bounding_box("T_Cyl")
        check("bounding_box refuses stale part", False, "no error")
    except ToolError as e:
        check("bounding_box refuses stale part", "not up to date" in str(e), str(e)[:80])
    await server.update_part()
    b = await server.bounding_box("T_Cyl")
    check("bounding_box cylinder exact", "min [290.0, -3.0, 0.0]  max [310.0, 17.0, 5.0]" in b, tail(b, 2))
    b = await server.bounding_box()
    check("bounding_box whole part spans all bodies", "max [310.0, 50.0, 60.0]" in b, tail(b, 2))
    b = await server.bounding_box("T_BoxPad")
    check("bounding_box one feature", "min [200.0, 0.0, 0.0]  max [210.0, 10.0, 10.0]" in b, tail(b, 2))

    t = await server.product_tree()
    check("product_tree lists root + shape", "[root]" in t and "3D Shape" in t, tail(t, 3))
    i = await server.product_info()
    check("product_info root attributes", "PLM_ExternalID=" in i and "V_usage=" in i, tail(i, 4))
    try:
        await server.product_info("9")
        check("product_info bad path refused", False)
    except ToolError as e:
        check("product_info bad path refused", "No child '9'" in str(e), str(e))

    m = await server.measure()
    check("measure has matrix + box", "Principal moments" in m and "Inertia box" in m, tail(m, 8))

    f = await server.find("*Holes*")
    check("find by name", "Base_Holes" in f, tail(f, 6))
    f = await server.find("*", type="Pocket")
    check("find by type", "Pocket" in f, tail(f, 4))

    img = await server.screenshot(views=["iso", "top", "+x", "+y"], size=1000)
    shutil.copy(img.path, os.path.join(HERE, "tests", "sheet.jpg"))
    check("multi-view screenshot", os.path.getsize(img.path) > 10000, img.path)

    d = await server.rollback("t", dry_run=True)
    check("rollback dry run lists work", "DRY RUN" in d and "T_Box" in d, tail(d, 6))

    r = await server.rollback("t")
    check("rollback MATCH", "MATCH:" in r and "MISMATCH" not in r, tail(r, 10))

    end = await server.describe_part()
    vol1 = end.split("'volume_mm3': ")[1].split(",")[0]
    check("model back to start", vol0 == vol1 and "T_Box" not in end and "Construction" not in end
          and "Base_Length" not in end, f"{vol0} -> {vol1}")
    p = await server.parameters("FirstLimit")
    check("parameters restored", "Bracket_Pad\\FirstLimit\\Length = 40mm" in p, tail(p, 4))

    print(server.recipes())


async def guarded():
    try:
        await main()
    finally:
        if "t" in server._state["checkpoints"] and not any(n == "rollback MATCH" for n, _ in results):
            print("cleanup rollback:", tail(await server.rollback("t"), 6))


asyncio.run(guarded())
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
