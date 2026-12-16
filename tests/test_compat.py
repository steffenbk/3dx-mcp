"""Client-compatibility checks (no CATIA needed for the schema part).

Run:  python tests/test_compat.py            schema checks
      python tests/test_compat.py --http      also start the server on 127.0.0.1 and call it
                                              over streamable HTTP with the generic MCP client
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

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail else ""))


def schemas():
    ts = asyncio.run(server.mcp.list_tools())
    bad = [t.name for t in ts if any(k in json.dumps(t.input_schema) for k in ("anyOf", "oneOf", "allOf", "$ref"))]
    check("no union/$ref schemas (Gemini, OpenAI-compatible and local stacks)", not bad, str(bad))
    sp = next(t for t in ts if t.name == "set_parameters").input_schema
    check("set_parameters values are plain strings",
          sp["properties"]["values"]["additionalProperties"] == {"type": "string"}, json.dumps(sp)[:160])
    check("guide tool present", any(t.name == "guide" for t in ts))
    # numbers and booleans from a client are still accepted (coerced to strings)
    from pydantic import TypeAdapter
    got = TypeAdapter(server.StrMap).validate_python({"A": 45, "B": True, "C": "25mm"})
    check("numbers/bools accepted for StrMap", got == {"A": "45", "B": "true", "C": "25mm"}, str(got))
    got = TypeAdapter(server.StrList).validate_python([5, 12.5, "15mm"])
    check("numbers accepted for StrList", got == ["5", "12.5", "15mm"], str(got))
    check("decimal point parsed regardless of Windows locale", server._num("12.5") == 12.5 and server._num("25mm") is None)


async def http_roundtrip(port=8765):
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py"), "--http", "--port", str(port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        time.sleep(4)
        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp") as streams:
            async with ClientSession(streams[0], streams[1]) as s:
                await s.initialize()
                tools = await s.list_tools()
                check("HTTP: tools listed", len(tools.tools) >= 30, str(len(tools.tools)))
                g = await s.call_tool("guide", {})
                check("HTTP: guide callable", "Quick start" in g.content[0].text)
                st = await s.call_tool("catia_status", {})
                check("HTTP: catia_status reaches CATIA", "Mode:" in st.content[0].text, st.content[0].text.splitlines()[0])
                shot = await s.call_tool("screenshot", {"view": "current", "size": 400})
                kinds = [c.type for c in shot.content]
                txt = next((c.text for c in shot.content if c.type == "text"), "")
                check("HTTP: screenshot returns image + saved path text", "image" in kinds and "Saved:" in txt
                      and os.path.exists(txt.split("Saved: ")[1].strip()), f"{kinds} {txt}")
    finally:
        proc.terminate()
        proc.wait(10)


schemas()
if "--http" in sys.argv:
    asyncio.run(http_roundtrip())
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
