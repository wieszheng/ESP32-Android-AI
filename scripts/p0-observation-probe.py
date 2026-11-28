#!/usr/bin/env python3
"""P0-2 offline contract probe: screenshot -> action observation binding.

No board, no phone, no adb. Covers both the pure ObservationStore decisions
(TTL, consume, supersede, resolution change, strict mode) and the real MCP
dispatch path against the mock transport (screenshot issues an id, actions
validate / consume it, intent replay stays compatible).

    python scripts/p0-observation-probe.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["ANDROID_AGENT_TRANSPORT"] = "mock"
os.environ["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-obs-probe-")
os.environ["ANDROID_AGENT_SCRCPY"] = "0"

from host import config as C                 # noqa: E402
from host import daemon as D                 # noqa: E402
from host.observations import ObservationStore  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def ck(name: str, cond, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))


def raises(fn, *args, **kw) -> str:
    try:
        fn(*args, **kw)
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return ""


async def rpc(srv, i: int, method: str, params: dict | None = None) -> dict:
    msg = {"jsonrpc": "2.0", "id": i, "method": method}
    if params is not None:
        msg["params"] = params
    return await srv.handle(msg)


def text_of(resp: dict) -> dict:
    return json.loads(resp["result"]["content"][0]["text"])


def tool(srv, i: int, name: str, args: dict | None = None):
    return rpc(srv, i, "tools/call", {"name": name, "arguments": args or {}})


# --- pure store decisions ----------------------------------------------------

def store_checks() -> None:
    import time
    # All injected `now` values share one monotonic base: mixing a fake
    # timestamp with the real time.monotonic() would make every observation
    # look instantly expired.
    base = time.monotonic()
    s = ObservationStore(ttl_s=60.0, strict=False)
    o1 = s.issue(1080, 2376, "scrcpy", now=base)
    ck("issue returns obs- id + active state",
       o1.id.startswith("obs-") and o1.state == "active", o1.id)
    ck("issue records frame size + source",
       (o1.width, o1.height, o1.source) == (1080, 2376, "scrcpy"))
    ck("frameTime is ISO 8601", "T" in o1.frame_time, o1.frame_time)

    o2 = s.issue(1080, 2376, "scrcpy", now=base + 1)
    ck("new screenshot supersedes the old one",
       o1.state == "superseded" and o2.state == "active")
    ck("superseded id is rejected",
       "superseded" in raises(s.validate, o1.id, now=base + 1))

    ck("valid id resolves", s.validate(o2.id, now=base + 2) is o2)
    ck("consume marks consumed",
       s.consume(o2.id, now=base + 2) is True and o2.state == "consumed")
    ck("consumed id is rejected",
       "consumed" in raises(s.validate, o2.id, now=base + 2))
    ck("double consume is a no-op", s.consume(o2.id, now=base + 2) is False)

    s2 = ObservationStore(ttl_s=60.0, strict=False)
    o3 = s2.issue(1080, 2376, now=base)
    ck("TTL expiry is enforced",
       "expired" in raises(s2.validate, o3.id, now=base + 61))
    s2b = ObservationStore(ttl_s=60.0, strict=False)
    o3b = s2b.issue(1080, 2376, now=base)
    ck("just inside TTL is still valid",
       s2b.validate(o3b.id, now=base + 59) is o3b)

    s3 = ObservationStore(ttl_s=60.0, strict=False)
    o4 = s3.issue(1080, 2376, now=base)
    ck("resolution change is rejected",
       "resolution" in raises(s3.validate, o4.id, 720, 1280, now=base + 1))
    ck("resolution change invalidates the observation",
       s3.get(o4.id).state == "invalidated")

    ck("unknown id is rejected",
       "unknown" in raises(s3.validate, "obs-does-not-exist"))
    ck("non-string id is rejected",
       "expected a string" in raises(s3.validate, 123))

    strict = ObservationStore(strict=True)
    ck("strict mode requires an id",
       "required" in raises(strict.validate, None))
    ck("lenient mode allows an omitted id",
       ObservationStore(strict=False).validate(None) is None)

    s4 = ObservationStore(strict=False)
    s4.issue(1080, 2376, now=base)
    s4.issue(1080, 2376, now=base + 1)
    ck("invalidate_all counts active observations",
       s4.invalidate_all("stop") == 1)
    ck("invalidate_all blocks later validation",
       "invalidated" in raises(s4.validate, s4.status()["lastId"], now=base + 2))
    ck("status advertises TTL + strict + policy",
       s4.status()["ttlSeconds"] == 60.0 and
       "strict" in s4.status() and
       s4.status()["policy"]["expiresAfterSeconds"] == 60.0)


# --- MCP dispatch path (mock transport) -------------------------------------

async def daemon_checks() -> None:
    rt = D.Runtime()
    await rt.start()
    srv = D.MCPServer(rt)
    i = 0

    async def call(name, args=None):
        nonlocal i
        i += 1
        return await tool(srv, i, name, args)

    names = [t["name"] for t in (await rpc(srv, 900, "tools/list"))["result"]["tools"]]
    ck("tool count matches the explicit tool sets",
       len(names) == len(D.DEVICE_TOOLS) + len(D.LOCAL_TOOLS), str(len(names)))
    schemas = {t["name"]: t["inputSchema"]["properties"]
               for t in (await rpc(srv, 901, "tools/list"))["result"]["tools"]}
    ck("every input tool schema exposes observation_id",
       all("observation_id" in schemas[n] for n in D.INPUT_TOOLS))
    ck("screenshot schema has no observation_id",
       "observation_id" not in schemas["screenshot"])
    ck("additionalProperties stays false for input tools",
       all(t["inputSchema"]["additionalProperties"] is False
           for t in (await rpc(srv, 902, "tools/list"))["result"]["tools"]
           if t["name"] in D.INPUT_TOOLS))

    shot = await call("screenshot")
    meta = json.loads(shot["result"]["content"][0]["text"])
    oid = meta.get("observationId")
    ck("screenshot issues observationId", isinstance(oid, str) and oid.startswith("obs-"))
    ck("screenshot returns frameTime + TTL + strict",
       "T" in meta.get("frameTime", "") and
       meta.get("observationTtlSeconds") == C.OBSERVATION_TTL_S and
       meta.get("observationStrict") is False)

    ok = await call("tap", {"x": 540, "y": 1000, "observation_id": oid})
    ck("action with a valid observation_id succeeds",
       not ok["result"].get("isError", False) and text_of(ok)["changed"] is True,
       str(ok["result"])[:200])
    again = await call("tap", {"x": 100, "y": 200, "observation_id": oid})
    ck("reusing a consumed observation is rejected",
       again["result"].get("isError") is True and
       "consumed" in again["result"]["content"][0]["text"])

    # Supersede needs two screenshots taken WITHOUT an input in between.
    shot_a = await call("screenshot")
    oid_a = json.loads(shot_a["result"]["content"][0]["text"])["observationId"]
    shot_b = await call("screenshot")
    oid_b = json.loads(shot_b["result"]["content"][0]["text"])["observationId"]
    ck("second screenshot issues a different id", oid_a != oid_b and oid_b != oid)
    sup = await call("tap", {"x": 100, "y": 200, "observation_id": oid_a})
    ck("superseded observation is rejected",
       sup["result"].get("isError") is True and
       "superseded" in sup["result"]["content"][0]["text"],
       sup["result"]["content"][0]["text"][:200])

    lenient = await call("tap", {"x": 300, "y": 400})
    ck("lenient mode keeps no-id actions working",
       not lenient["result"].get("isError", False))

    bad = await call("tap", {"x": "not-a-number", "y": 1, "observation_id": oid_b})
    ck("invalid action is rejected", bad["result"].get("isError") is True)
    retry = await call("tap", {"x": 300, "y": 400, "observation_id": oid_b})
    ck("a failed action does NOT consume the observation",
       not retry["result"].get("isError", False),
       retry["result"]["content"][0]["text"][:200])

    hist = await call("history_show", {"limit": 50})
    ck("history records the observation id",
       any(r.get("request", {}).get("observationId") == oid
           for r in text_of(hist)["history"]))
    ck("build_request only adds observationId when supplied",
       D.build_request("tap", {"x": 1, "y": 2}) == {"cmd": "tap", "pts": [1, 2]} and
       D.build_request("tap", {"x": 1, "y": 2, "observation_id": "obs-x"}) ==
       {"cmd": "tap", "pts": [1, 2], "observationId": "obs-x"})

    await rt.close()

    # Strict mode: an external Agent MUST bind every action to a screenshot.
    prev = C.OBSERVATION_STRICT
    C.OBSERVATION_STRICT = True
    try:
        strict_rt = D.Runtime()
        await strict_rt.start()
        ssrv = D.MCPServer(strict_rt)
        s3 = await tool(ssrv, 1, "screenshot")
        sid = json.loads(s3["result"]["content"][0]["text"])["observationId"]
        blind = await tool(ssrv, 2, "tap", {"x": 540, "y": 1000})
        ck("strict mode refuses a blind action",
           blind["result"].get("isError") is True and
           "required" in blind["result"]["content"][0]["text"])
        bound = await tool(ssrv, 3, "tap", {"x": 540, "y": 1000,
                                            "observation_id": sid})
        ck("strict mode accepts a bound action",
           not bound["result"].get("isError", False))
        # intent replay is an explicit batch: internal calls skip the binding.
        await tool(ssrv, 4, "intent_save", {
            "name": "obs_probe", "steps": [{"action": "tap", "x": 500, "y": 500}]})
        replay = await tool(ssrv, 5, "intent_run", {"name": "obs_probe"})
        ck("strict mode keeps intent_run replay working",
           not replay["result"].get("isError", False) and
           text_of(replay).get("ok") is True,
           replay["result"]["content"][0]["text"][:200])
        await strict_rt.close()
    finally:
        C.OBSERVATION_STRICT = prev


if __name__ == "__main__":
    store_checks()
    asyncio.run(daemon_checks())
    bad = [c for c in CHECKS if not c[1]]
    for name, ok, detail in CHECKS:
        print(("  PASS  " if ok else "  FAIL  ") + name + ("" if ok else f"  [{detail}]"))
    print(f"\n{len(CHECKS) - len(bad)}/{len(CHECKS)} P0-2 observation assertions passed")
    sys.exit(1 if bad else 0)
