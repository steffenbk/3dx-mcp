"""Live checks for product components: product_measure, focus_part and the read tools on a
component, write tools refused. Changes nothing in the model.

Needs: a Physical Product with at least one component that has a 3D Shape, open and active
in CATIA. With --regress it also checks measure/sketch_info on a plain Part tab (it switches
to the first tab whose active object is a Part, then back).

Run:  python tests/test_product.py [--regress]
"""
import asyncio
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import server  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail else ""))


def head(s, n=4):
    return "\n     ".join(str(s).strip().splitlines()[:n])


async def refused(name, coro, words):
    try:
        out = await coro
        check(name, False, f"not refused: {head(out, 2)}")
    except ToolError as e:
        check(name, any(w in str(e) for w in words), str(e)[:160])


def num(pattern, text):
    m = re.search(pattern, text)
    return float(m.group(1)) if m else None


async def main():
    await server.focus_part("")
    try:
        tree = await server.product_tree(depth=3, positions=True)
    except ToolError as e:
        check("a product is the active tab", False, str(e))
        return
    paths = re.findall(r"\[(\d+(?:/\d+)*)\]", tree)
    check("product is open with components", bool(paths), head(tree, 6))
    if not paths:
        return

    pm = await server.product_measure()
    check("product_measure: components add up to total", "= total" in pm, head(pm, 8))
    total = num(r"Product total: volume ([\d.]+)", pm)

    bom = await server.product_bom()
    qty = sum(int(q) for q in re.findall(r"^\s*(\d+) x ", bom, re.M))
    psum = num(r"sum to ([\d.]+) kg", bom)
    ptot = num(r"product total ([\d.]+) kg", bom)
    check("product_bom: quantities and mass add up", qty >= 1 and psum is not None and ptot is not None
          and abs(psum - ptot) < 1e-3, head(bom, 4))

    cn = await server.connections()
    check("connections reads the collection", "engineering connection(s)" in cn, head(cn, 2))

    bx = await server.product_box()
    mn = re.search(r"min \[([^\]]+)\]\s+max \[([^\]]+)\]", bx)
    lo = [float(v) for v in mn.group(1).split(",")] if mn else None
    hi = [float(v) for v in mn.group(2).split(",")] if mn else None
    cogs = [[float(v) for v in c.split(",")] for c in re.findall(r"\] [^\n]*COG \[([^\]]+)\]", pm)]
    inside = lo is not None and cogs and all(all(lo[k] - 1e-3 <= c[k] <= hi[k] + 1e-3 for k in range(3)) for c in cogs)
    check("product_box contains every component COG", inside, head(bx, 2) + f"\n     {len(cogs)} COGs")

    await refused("part tool on a product without focus says what to do",
                  server.describe_part(), ["focus_part"])

    # first component that has a Part
    target = None
    for p in paths:
        try:
            f = await server.focus_part(p)
            target = p
            break
        except ToolError:
            continue
    check("focus_part on a component", target is not None, head(f if target else "", 6))
    if target is None:
        return
    occ_vol = num(r"in the product: volume ([\d.]+)", f)

    d = await server.describe_part()
    vol = num(r"'volume_mm3': ([\d.]+)", d)
    check("describe_part works on the component", vol is not None and occ_vol is not None
          and abs(vol - occ_vol) < 1e-3, f"part {vol} mm3, occurrence {occ_vol} mm3")
    check("component volume <= product total", vol is not None and total is not None and vol <= total + 1e-3)

    m = await server.measure()
    check("measure: part + assembly coordinates, matrix via VBScript object arg",
          "In the product: COG" in m and "Principal moments" in m and "Density implied" in m, head(m, 5))

    pr = await server.parameters(limit=5)
    check("parameters works", "=" in pr, head(pr, 3))

    sk = re.search(r"sketch (\S+)", d)
    if sk:
        si = await server.sketch_info(sk.group(1))
        check("sketch_info (VBScript with sketch object)", "Absolute axis" in si, head(si, 2))
    feat = re.search(r"\n  (Pad|Pocket|Shaft)\s+(\S+)", d)
    if feat:
        tp = await server.topology(feat.group(2), limit=3)
        check("topology on a component feature", "face" in tp.lower(), head(tp, 3))
    bb = await server.bounding_box()
    check("bounding_box on the component", "size" in bb, head(bb, 2))

    words = ["not offered inside a product"]
    await refused("set_parameters refused", server.set_parameters({"NoSuchParam": "1"}), words)
    await refused("update_part refused", server.update_part(), words)
    await refused("check_part refused", server.check_part(), words)
    await refused("tree_edit refused", server.tree_edit("hide", ["PartBody"]), words)
    await refused("rollback refused", server.rollback("none"), words + ["No checkpoint"])

    await refused("bad path refused", server.focus_part("99"), ["No child"])
    c = await server.focus_part("")
    check("focus cleared", "cleared" in c)
    await refused("after clear the product needs focus again", server.describe_part(), ["focus_part"])

    if "--regress" in sys.argv:
        app = server._app()
        start = app.ActiveWindow.Caption
        ws = app.Windows
        part_win = None
        for i in range(1, ws.Count + 1):
            w = ws.Item(i)
            w.Activate()
            if server._tab_part() is not None:
                part_win = w
                break
        if part_win is None:
            check("regression: a Part tab exists", False)
        else:
            m2 = await server.measure()
            check("regression: measure on a Part tab", "Principal moments" in m2 and "In the product" not in m2,
                  head(m2, 2))
            d2 = await server.describe_part()
            sk2 = re.search(r"sketch (\S+)", d2)
            if sk2:
                s2 = await server.sketch_info(sk2.group(1))
                check("regression: sketch_info on a Part tab", "Absolute axis" in s2, head(s2, 2))
        for i in range(1, ws.Count + 1):
            if ws.Item(i).Caption == start:
                ws.Item(i).Activate()
                break

    print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")


asyncio.run(main())
