"""Live checks for server.py safety features. Needs 3DEXPERIENCE open with a Part.

Run:  python tests/test_server.py
Leaves the model as it found it (creates and deletes one parameter, T_McpCheck).
"""
import asyncio
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import server  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail else ""))


async def main():
    d = await server.describe_part()
    check("describe_part lists bracket + inertia", "Bracket_Pad" in d and "volume_mm3" in d, d.splitlines()[0])

    r = await server.execute_python("part = catia.ActiveEditor.ActiveObject; print(part.Name)")
    check("no-op code -> modified=no", "modified=no" in r, r.splitlines()[-1])

    r = await server.execute_python(
        "p = part.Parameters.CreateDimension('T_McpCheck', 'LENGTH', 5.0)")
    check("create parameter -> modified=yes", "modified=yes" in r and "T_McpCheck" not in "" , r.split("---")[-1].strip()[:200])

    r = await server.execute_python("p.Value = 7.0")
    check("edit parameter value -> reported", "modified=yes" in r and "5mm -> 7mm" in r.replace(",", "."), r.split("---")[-1].strip()[:200])

    try:
        await server.execute_python("x = part.Bodies.Item('NoSuchBody')")
        check("COM error -> ToolError", False, "no error raised")
    except ToolError as e:
        check("COM error -> ToolError with message + report", "change report" in str(e) and "failed" in str(e), str(e).splitlines()[-6:][0])

    r = await server.execute_python(
        "sel = catia.ActiveEditor.Selection; sel.Clear(); sel.Add(p); sel.Delete(); sel.Clear()")
    check("delete parameter -> modified=yes", "modified=yes" in r)

    try:
        await server.run_vbscript("Function CATMain()\nCATMain = 0#\nEnd Function")
        check("vbscript compile error -> ToolError", False)
    except ToolError as e:
        check("vbscript compile error -> ToolError", "compilation error" in str(e), str(e).splitlines()[2])

    # busy guard: occupy the COM thread, then call again
    slow = asyncio.ensure_future(server._run("slow-test", time.sleep, 3))
    await asyncio.sleep(0.3)
    try:
        await server.catia_status()
        check("busy guard", False, "second call was accepted")
    except ToolError as e:
        check("busy guard refuses while busy", "still busy with 'slow-test'" in str(e))
    await slow

    # cancel: cancel a running call, then the next call carries a NOTE
    t = asyncio.ensure_future(server._run("cancel-test", time.sleep, 1.5))
    await asyncio.sleep(0.2)
    t.cancel()
    try:
        await t
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(1.8)
    s = await server.catia_status()
    check("cancelled call reported on next call", s.startswith("NOTE: the cancelled call 'cancel-test'"), s.splitlines()[0])

    d2 = await server.describe_part()
    check("model back to start (no T_McpCheck)", "T_McpCheck" not in d2)


def read_only_tools():
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    env = dict(os.environ, CATIA_MCP_READ_ONLY="1")
    p = subprocess.run([sys.executable, os.path.join(HERE, "server.py")], input="\n".join(json.dumps(m) for m in msgs) + "\n",
                       capture_output=True, text=True, env=env, timeout=60)
    names = []
    for line in p.stdout.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("id") == 2:
            names = [t["name"] for t in msg["result"]["tools"]]
    check("read-only mode hides code tools", names and "execute_python" not in names and "run_vbscript" not in names
          and "describe_part" in names, str(names))


asyncio.run(main())
read_only_tools()
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
