"""Live checks for platform_search / platform_open. Needs 3DEXPERIENCE open and logged in.

Run:  python tests/test_platform.py            (search only: changes nothing)
      python tests/test_platform.py --open     (also opens one 3D Part you own in a new tab;
                                                nothing is changed on the platform; close the
                                                tab by hand afterwards)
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
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail else ""))


def head(s, n=4):
    return "\n     ".join(str(s).strip().splitlines()[:n])


def hits(text):
    m = re.search(r"(\d+) hit\(s\)", text)
    return int(m.group(1)) if m else -1


def rows(text):
    return [ln for ln in text.splitlines() if re.match(r"\s*\d+\. ", ln)]


async def main():
    # no criteria is refused before CATIA is asked
    try:
        await server.platform_search()
        check("search without criteria refused", False)
    except ToolError as e:
        check("search without criteria refused", "at least one criterion" in str(e), str(e)[:100])

    # contains-match on the title, newest first
    r = await server.platform_search(name="bracket")
    check("name contains-match finds hits", hits(r) > 0 and bool(rows(r)), head(r))
    first = rows(r)[0] if rows(r) else ""
    pid = re.search(r"id=(\S+)", first).group(1) if first else ""

    # exact id gives exactly that object
    r2 = await server.platform_search(id=pid, sort="")
    check("exact id gives one hit", hits(r2) == 1 and pid in r2, head(r2, 2))

    # criteria are ANDed: name + its own id still one hit; name + nonsense id none
    r3 = await server.platform_search(name="bracket", id="no-such-id-xyz", sort="")
    check("criteria are ANDed", hits(r3) == 0, head(r3, 1))

    # mine = owner is the logged-in user
    r4 = await server.platform_search(mine=True, sort="")
    check("mine=True finds own objects", hits(r4) > 0, head(r4, 1))

    # 3D Shapes and paging (shapes named '3D Shape...' are the default names)
    r5 = await server.platform_search(name="3D Shape*", type="shape", sort="")
    p2 = await server.platform_search(name="3D Shape*", type="shape", sort="", page=2) if hits(r5) > 60 else ""
    check("shape search + page 2 differs", hits(r5) > 0 and (not p2 or (
        len(rows(p2)) <= 60 and rows(p2)[0].split(".", 1)[1] != rows(r5)[0].split(".", 1)[1])),
          head(r5, 2) + (f"\n     page2 ({len(rows(p2))} rows): " + rows(p2)[0] if p2 else ""))

    # unknown type is reported, not crashed
    try:
        await server.platform_search(name="x", type="NoSuchType")
        check("bad type gives a clear error", False)
    except ToolError as e:
        check("bad type gives a clear error", "Search failed" in str(e) or "NoSuchType" in str(e), str(e)[:120])

    # open by row needs a search first; bad row refused
    try:
        await server.platform_open(row=999)
        check("bad row refused", False)
    except ToolError as e:
        check("bad row refused", "No row 999" in str(e), str(e)[:100])

    if "--open" in sys.argv:
        r6 = await server.platform_search(mine=True, attributes={"V_usage": "3DPart"})
        rs = rows(r6)
        check("found an own 3D Part to open", bool(rs), head(r6, 2))
        if rs:
            before = await server.windows()
            o = await server.platform_open(row=1)
            after = await server.windows()
            n0 = int(before.split()[0]); n1 = int(after.split()[0])
            check("platform_open opens a new tab", n1 == n0 + 1 and "Opened" in o, o)
            st = await server.catia_status()
            check("status after open", "ActiveObject" in st, head(st, 8))

    print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")


asyncio.run(main())
