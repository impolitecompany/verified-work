"""Start a throwaway local Anvil node for tests and local measurements. Nothing here can reach a real network."""

from __future__ import annotations

import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

LOCAL_CHAIN_ID = 31337
LOCAL_HOST = "127.0.0.1"


def find_anvil() -> Path | None:
    """~/.foundry/bin/anvil, else whatever `anvil` is on PATH, else None."""
    default = Path.home() / ".foundry" / "bin" / "anvil"
    if default.exists():
        return default
    found = shutil.which("anvil")
    return Path(found) if found else None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((LOCAL_HOST, 0))
        return int(probe.getsockname()[1])


def _accepting(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        return probe.connect_ex((LOCAL_HOST, port)) == 0


@contextmanager
def running_anvil(accounts: int = 10, startup_timeout: float = 15.0) -> Iterator[str]:
    """Run anvil on a free loopback port with its default dev accounts; yields the RPC URL.

    No fork URL is ever passed, so the node is a fresh local chain with chain id 31337.
    """
    binary = find_anvil()
    if binary is None:
        raise FileNotFoundError("anvil is not installed")
    port = _free_port()
    command = [
        str(binary), "--host", LOCAL_HOST, "--port", str(port), "--chain-id", str(LOCAL_CHAIN_ID),
        "--accounts", str(accounts), "--silent",
    ]  # fmt: skip
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + startup_timeout
        while not _accepting(port):
            if process.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("anvil did not start")
            time.sleep(0.05)
        yield f"http://{LOCAL_HOST}:{port}"
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
