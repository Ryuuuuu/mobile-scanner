"""A local, line-framed MCP client for the Maestro CLI."""

import json
import os
import queue
import shutil
import subprocess
import threading
from pathlib import Path


def executable():
    pinned = (
        Path(os.getenv("LOCALAPPDATA", ".")) / "mobile-scanner/tools/cli-2.13.0/maestro/bin/maestro.bat"
    )
    path = os.getenv("MAESTRO_BIN") or shutil.which("maestro") or pinned
    if not Path(path).is_file():
        raise RuntimeError("Install Maestro CLI or set MAESTRO_BIN to its executable.")
    return str(path)


class Maestro:
    def __enter__(self):
        self.messages = queue.Queue()
        self.sequence = 0
        self.process = subprocess.Popen(
            [executable(), "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "MAESTRO_CLI_NO_ANALYTICS": "1"},
        )
        threading.Thread(target=self._read, daemon=True).start()
        try:
            init = self.request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "mobile-scanner", "version": "1"},
                },
            )
            self.server = init["serverInfo"]
            self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.tools = {t["name"]: t for t in self.request("tools/list", {})["tools"]}
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def _read(self):
        for line in self.process.stdout:
            try:
                self.messages.put(json.loads(line))
            except (ValueError, UnicodeError):
                continue
        self.messages.put(None)

    def send(self, message):
        self.process.stdin.write((json.dumps(message, ensure_ascii=True) + "\n").encode())
        self.process.stdin.flush()

    def request(self, method, params, timeout=95):
        from time import monotonic

        self.sequence += 1
        self.send({"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params})
        deadline = monotonic() + timeout
        while True:
            try:
                msg = self.messages.get(timeout=max(0, deadline - monotonic()))
            except queue.Empty as exc:
                raise ConnectionError(
                    f"Maestro MCP timed out during {method}; checkpoint retained"
                ) from exc
            if msg is None:
                raise ConnectionError("Maestro MCP closed the connection; checkpoint retained")
            if msg.get("id") == self.sequence:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"])[:600])
                return msg["result"]

    def call(self, name, **args):
        result = self.request("tools/call", {"name": name, "arguments": args})
        parts = [part["text"] for part in result.get("content", []) if part["type"] == "text"]
        if result.get("isError"):
            raise RuntimeError(f"Maestro {name}: {' '.join(parts)[:550]}")
        return "\n".join(parts)

    def __exit__(self, *_):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(self.process.pid), "/T", "/F"], capture_output=True
                )
            else:
                self.process.kill()
            self.process.wait(timeout=10)
