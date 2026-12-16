"""Per-user relay on Linux. Only runs while this user's outbound Mac SSH is alive."""

import asyncio
import fcntl
import json
import os
import socket
import struct
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PATH = ROOT / "routing.sock"
MAX = 160000
STALE_SECONDS = 75


async def main():
    os.umask(0o077)
    lock = (ROOT / "link.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    PATH.unlink(missing_ok=True)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX)
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    pending = {}

    async def accept(r, w):
        k = uuid.uuid4().hex
        try:
            cred = w.get_extra_info("socket").getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, 12
            )
            if struct.unpack("3i", cred)[1] != os.getuid() or len(pending) >= 8:
                return
            req = json.loads(await asyncio.wait_for(r.readline(), 4))
            f = pending[k] = loop.create_future()
            print(json.dumps([k, req], ensure_ascii=False), flush=True)
            data = await asyncio.wait_for(f, 125)
            w.write(json.dumps(data, ensure_ascii=False).encode() + b"\n")
            await w.drain()
        except (ValueError, TimeoutError, OSError):
            pass
        finally:
            pending.pop(k, None)
            w.close()

    try:
        async with await asyncio.start_unix_server(accept, path=str(PATH), limit=MAX):
            while line := await asyncio.wait_for(reader.readline(), STALE_SECONDS):
                key, data = json.loads(line)
                f = pending.get(key)
                if f and not f.done():
                    f.set_result(data)
    except TimeoutError:
        return
    finally:
        PATH.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(main())
