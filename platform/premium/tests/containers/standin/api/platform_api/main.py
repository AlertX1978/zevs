"""Stand-in for the API: a small program whose behaviour the test chooses.

/premium/behaviour/<folder>.json, read at each start:
  start_after S   the server listens only after S seconds
  crash           the factory raises
  hang            the health address never answers
  claim NAME      health names another folder
  end_after S     the program ends S seconds after its first good answer
  memory_after S  it takes memory until the system kills it, S seconds after its first good answer
  memory_times N  it does that only N times in this container
  ignore_term     SIGTERM is ignored
"""

import asyncio
import json
import os
import signal
from pathlib import Path

import zt_lib
from zevs_premium.launcher import health_field


def build():
    folder = health_field(__file__)["package"]
    try:
        how = json.loads(Path(f"/premium/behaviour/{folder}.json").read_text())
    except OSError:
        how = {}
    print(f"standin: {folder} begins, library of the {zt_lib.WHERE}", flush=True)
    if how.get("crash"):
        raise RuntimeError("invented failure at the start")
    once = []

    async def eat():
        await asyncio.sleep(how["memory_after"])
        counted = Path("/tmp/memory-kills")
        times = int(counted.read_text()) if counted.exists() else 0
        if times >= how.get("memory_times", times + 1):
            return
        counted.write_text(str(times + 1))
        taken = []
        while True:
            taken.append(bytearray(os.urandom(1024 * 1024)) * 8)
            await asyncio.sleep(0)

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            await asyncio.sleep(how.get("start_after", 0))
            if how.get("ignore_term"):
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        if how.get("hang"):
            await asyncio.sleep(10**6)
        premium = health_field(__file__)
        premium["package"] = how.get("claim", premium["package"])
        body = {"status": "ok", "premium": premium, "library": zt_lib.WHERE}
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": json.dumps(body).encode()})
        if not once:
            once.append(True)
            loop = asyncio.get_running_loop()
            if "end_after" in how:
                loop.call_later(how["end_after"], os._exit, 1)
            if "memory_after" in how:
                once.append(loop.create_task(eat()))

    return app
