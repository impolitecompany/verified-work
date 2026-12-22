"""`python -m vw_service.serve`: uvicorn, with a pause between the stop signal and the end of listening.

When a deployment replaces this copy, the platform removes it from service discovery and signals it at the same
moment, but the gateway goes on sending requests here until its own list is refreshed. So the signal starts a
timer: this copy keeps answering for `VW_DRAIN_SECONDS`, then stops accepting and finishes what it has.
"""

from __future__ import annotations

import os
import threading
from types import FrameType

import uvicorn


class DrainingServer(uvicorn.Server):
    drain_seconds = 0.0
    _draining = False

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        if self._draining or self.drain_seconds <= 0:  # a second signal stops it now
            super().handle_exit(sig, frame)
            return
        self._draining = True
        timer = threading.Timer(self.drain_seconds, super().handle_exit, (sig, frame))
        timer.daemon = True
        timer.start()


def main() -> None:
    config = uvicorn.Config("vw_service.app:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
    server = DrainingServer(config)
    server.drain_seconds = float(os.environ.get("VW_DRAIN_SECONDS", "0"))
    server.run()


if __name__ == "__main__":
    main()
