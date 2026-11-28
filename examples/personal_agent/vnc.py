"""Real RFB client over the signed WebSocket preview; no external VNC library."""
import asyncio
import hashlib
import struct

import websockets


async def check(url, *, target_url, revoke):
    """Negotiate RFB, receive a framebuffer, inject keyboard/mouse, revoke live access."""
    uri = url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    async with websockets.connect(uri, subprotocols=["binary"], max_size=2 ** 20) as ws:
        pending = bytearray()

        async def read(size):
            while len(pending) < size:
                payload = await ws.recv()
                if not isinstance(payload, bytes):
                    raise ValueError("VNC transport must be binary")
                pending.extend(payload)
            data = bytes(pending[:size])
            del pending[:size]
            return data

        async with asyncio.timeout(45):
            version = await read(12)
            assert version == b"RFB 003.008\n", version
            await ws.send(version)
            count = (await read(1))[0]
            methods = await read(count)
            assert 1 in methods, "Loopback VNC must offer None auth; outer preview authenticates access"
            await ws.send(b"\x01")
            assert await read(4) == b"\0\0\0\0"
            await ws.send(b"\x01")  # Shared desktop: human and agent can observe the same display.
            init = await read(24)
            width, height = struct.unpack("!HH", init[:4])
            name = (await read(struct.unpack("!I", init[20:24])[0])).decode(errors="replace")
            assert (width, height) == (1280, 900)
            # Ask for a predictable 32-bit RGB pixel format and raw encoding.
            pixel_format = struct.pack("!BBBBHHHBBB3x", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
            await ws.send(b"\0\0\0\0" + pixel_format)
            await ws.send(struct.pack("!BBHi", 2, 0, 1, 0))
            await ws.send(struct.pack("!BBHHHH", 3, 0, 0, 0, width, height))
            assert await read(2) == b"\0\0"
            rectangles = struct.unpack("!H", await read(2))[0]
            digest = hashlib.sha256()
            byte_count = 0
            for _ in range(rectangles):
                _, _, w, h, encoding = struct.unpack("!HHHHi", await read(12))
                assert encoding == 0, encoding
                pixels = await read(w * h * 4)
                digest.update(pixels)
                byte_count += len(pixels)
            assert byte_count > 0

            async def key(symbol, pressed):
                await ws.send(struct.pack("!BBHI", 4, int(pressed), 0, symbol))
                await asyncio.sleep(0.01)

            await ws.send(struct.pack("!BBHH", 5, 0, 300, 200))
            await ws.send(struct.pack("!BBHH", 5, 1, 300, 200))  # Focus the browser through real pointer input.
            await ws.send(struct.pack("!BBHH", 5, 0, 300, 200))
            await asyncio.sleep(0.2)
            await key(0xFFE3, True)  # Control-L focuses the Chromium address bar.
            await key(ord("l"), True)
            await key(ord("l"), False)
            await key(0xFFE3, False)
            await asyncio.sleep(0.2)
            for c in target_url:
                await key(ord(c), True)
                await key(ord(c), False)
            await asyncio.sleep(0.2)
            await key(0xFF0D, True)
            await key(0xFF0D, False)
            await asyncio.sleep(1)
            # Let the host confirm that the GUI input changed the live page.
            await revoke()
            try:
                while True:
                    await ws.recv()
            except websockets.ConnectionClosed as exc:
                assert exc.code == 1008, f"Expected policy close after revocation, got {exc.code}"
            return {"protocol": version.decode().strip(), "width": width, "height": height,
                    "desktop_name": name, "frame_bytes": byte_count, "frame_sha256": digest.hexdigest(),
                    "keyboard_and_pointer_sent": True, "live_revocation_closed": True}
