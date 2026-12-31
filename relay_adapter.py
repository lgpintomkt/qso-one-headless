"""Adapter for HAMNET Relay's local direct-WebRTC session protocol."""
import asyncio

from aiohttp import WSMsgType

from client import station


async def relay_session(browser, base, token):
    """Call only after Relay has authorized the browser and acquired its lock."""
    async with station(base, token) as session:
        control_ready = asyncio.Event()
        channels = {}

        async def inbound():
            async for message in browser:
                if message.type != WSMsgType.TEXT or not control_ready.is_set():
                    return
                data = message.json()
                kind = data.get("type")
                if kind in ("offer", "answer", "ice-candidate", "request-offer"):
                    await channels["media"].send_json(data)
                elif kind in ("pointer", "dpad", "back", "hold", "keyboard"):
                    await channels["control"].send_json(data)
                else:
                    return

        async def outbound(ws):
            async for message in ws:
                if message.type != WSMsgType.TEXT:
                    return
                await browser.send_str(message.data)

        async def connect():
            async with session.channel("events") as events:
                async with asyncio.timeout(session.startup_seconds):
                    async for msg in events:
                        if msg.type != WSMsgType.TEXT:
                            return
                        status = msg.json()
                        await browser.send_json({"stage": status["stage"]})
                        if status["state"] == "ready":
                            break
                        if status["state"] != "starting":
                            raise RuntimeError("Headless startup failed")
                    else:
                        raise RuntimeError("Headless events disconnected")
            async with session.channel("control") as control, session.channel("media") as media:
                for ws in (control, media):
                    if not (await ws.receive_json(timeout=15)).get("ready"):
                        raise RuntimeError("Station channel unavailable")
                channels.update(control=control, media=media)
                control_ready.set()
                await browser.send_json({"ready": True, "dpad": True, "pointer": True})
                await first(outbound(control), outbound(media))

        await first(inbound(), connect())


async def first(*jobs):
    tasks = [asyncio.create_task(job) for job in jobs]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
