"""Event loop factory for running the API under uvicorn.

psycopg's async mode cannot use the Proactor loop, which uvicorn picks by default
on Windows. Run with: `--loop app.loop:new_event_loop`.
"""

import asyncio
import sys


def new_event_loop() -> asyncio.AbstractEventLoop:
    if sys.platform == "win32":
        return asyncio.SelectorEventLoop()
    return asyncio.new_event_loop()
