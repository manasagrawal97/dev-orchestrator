"""Bounded, local JSONL transport for Codex App Server."""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from math import isfinite
from pathlib import Path
from typing import Any, Self


_MAX_FRAME = 1024 * 1024
_MAX_EVENTS = 256
_MAX_PENDING = 64
JsonObject = dict[str, Any]
RequestId = int | str


class TransportError(RuntimeError):
    pass


class ProtocolError(TransportError):
    pass


class TransportClosed(TransportError):
    pass


class ProcessExited(TransportClosed):
    def __init__(self, returncode: int | None) -> None:
        self.returncode = returncode
        super().__init__(f"App Server stdout closed (exit code {returncode})")


class RequestTimeout(TransportError):
    pass


class RpcError(TransportError):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        self.code = code
        self.message = message
        self.data = data
        super().__init__(f"App Server RPC {code}: {message}")


@dataclass(frozen=True)
class ServerMessage:
    method: str
    params: JsonObject
    request_id: RequestId | None


def check_timeout(value: float) -> None:
    if not isfinite(value) or value <= 0:
        raise ValueError("Timeout must be finite and positive")


def _reject_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant {value}")


class _JsonlConnection:
    """Owns one subprocess and delivers server messages to a single consumer."""

    def __init__(self, process: asyncio.subprocess.Process, timeout: float) -> None:
        self._process = process
        self._timeout = timeout
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[JsonObject]] = {}
        self._events: asyncio.Queue[ServerMessage | None] = asyncio.Queue(_MAX_EVENTS)
        self._failure: TransportError | None = None
        self._closing = False
        self._close_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._reader = asyncio.create_task(self._read())

    @classmethod
    async def spawn(
        cls, argv: Sequence[str], *, cwd: Path, env: Mapping[str, str],
        timeout: float,
    ) -> Self:
        check_timeout(timeout)
        process = await asyncio.wait_for(
            asyncio.create_subprocess_exec(
                *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                limit=_MAX_FRAME,
            ),
            timeout,
        )
        return cls(process, timeout)

    @property
    def available(self) -> bool:
        return self._failure is None and not self._closing and self._process.returncode is None

    async def request(self, method: str, params: JsonObject | None = None) -> JsonObject:
        self._check_open()
        if len(self._pending) >= _MAX_PENDING:
            raise TransportError("Too many pending App Server requests")
        self._next_id += 1
        request_id = self._next_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            async with asyncio.timeout(self._timeout):
                message: JsonObject = {"id": request_id, "method": method}
                if params is not None:
                    message["params"] = params
                await self._write(message)
                return await future
        except TimeoutError as exc:
            raise RequestTimeout(f"App Server request timed out: {method}") from exc
        finally:
            self._pending.pop(request_id)
            # A write can fail before the reader's error is awaited.
            if future.done() and not future.cancelled():
                future.exception()

    async def notify(self, method: str) -> None:
        try:
            await asyncio.wait_for(self._write({"method": method}), self._timeout)
        except TimeoutError as exc:
            raise RequestTimeout(f"App Server notification timed out: {method}") from exc

    async def receive(self, timeout: float | None = None) -> ServerMessage:
        if self._events.empty() and self._failure is not None:
            raise self._failure
        if timeout is not None:
            check_timeout(timeout)
        try:
            async with asyncio.timeout(timeout):
                message = await self._events.get()
        except TimeoutError as exc:
            raise RequestTimeout("Timed out waiting for an App Server event") from exc
        if message is None:
            assert self._failure is not None
            raise self._failure
        return message

    def _check_open(self) -> None:
        if self._failure is not None:
            raise self._failure
        if self._closing:
            raise TransportClosed("App Server transport is closing")
        if self._process.returncode is not None:
            raise ProcessExited(self._process.returncode)

    async def _write(self, message: JsonObject) -> None:
        frame = json.dumps(message, allow_nan=False).encode("utf-8") + b"\n"
        if len(frame) > _MAX_FRAME:
            raise ProtocolError("Outgoing App Server frame exceeds the size limit")
        async with self._write_lock:
            self._check_open()
            writer = self._process.stdin
            assert writer is not None
            try:
                writer.write(frame)
                await writer.drain()
            except asyncio.CancelledError:
                self._fail(TransportClosed("App Server write was interrupted"))
                raise
            except OSError as exc:
                error = TransportClosed("App Server write failed")
                self._fail(error)
                raise error from exc

    async def _read(self) -> None:
        stdout = self._process.stdout
        assert stdout is not None
        try:
            frames = 0
            while frame := await stdout.readline():
                if len(frame) > _MAX_FRAME or not frame.endswith(b"\n"):
                    raise ProtocolError("Oversized or incomplete App Server frame")
                message = json.loads(frame.decode("utf-8"), parse_constant=_reject_constant)
                self._dispatch(message)
                frames += 1
                if frames % 32 == 0:
                    # Buffered reads may finish without yielding. Give the
                    # bounded queue's consumer a chance to drain the burst.
                    await asyncio.sleep(0)
            if self._closing:
                self._fail(TransportClosed("App Server transport closed"))
            else:
                self._fail(ProcessExited(self._process.returncode))
        except (ValueError, RecursionError):
            self._fail(ProtocolError("Invalid App Server JSON or oversized frame"))
        except asyncio.QueueFull:
            self._fail(ProtocolError("App Server event queue exceeded its limit"))
        except TransportError as exc:
            self._fail(exc)
        except OSError:
            self._fail(TransportClosed("App Server stdout read failed"))
            return

        # Drain rejected output so a full pipe cannot hold up process shutdown.
        if self._failure is not None and isinstance(self._failure, ProtocolError):
            try:
                while await stdout.read(_MAX_FRAME):
                    pass
            except OSError:
                pass

    def _dispatch(self, message: Any) -> None:
        if not isinstance(message, dict) or message.get("jsonrpc", "2.0") != "2.0":
            raise ProtocolError("Invalid App Server message envelope")
        if "method" in message:
            method = message["method"]
            params = message.get("params", {})
            request_id = message.get("id")
            if (
                not isinstance(method, str) or not method
                or not isinstance(params, dict)
                or ("id" in message and type(request_id) not in (int, str))
                or "result" in message or "error" in message
            ):
                raise ProtocolError("Invalid App Server notification or request")
            self._events.put_nowait(ServerMessage(method, params, request_id))
            return

        request_id = message.get("id")
        if type(request_id) is not int or not 1 <= request_id <= self._next_id:
            raise ProtocolError("Unrecognized App Server response ID")
        if ("result" in message) == ("error" in message):
            raise ProtocolError("App Server response needs exactly one result or error")

        future = self._pending.get(request_id)
        if "result" in message:
            result = message["result"]
            if not isinstance(result, dict):
                raise ProtocolError("Expected an object in the App Server response")
            if future is not None and not future.done():
                future.set_result(result)
        else:
            error = message["error"]
            if (
                not isinstance(error, dict) or type(error.get("code")) is not int
                or not isinstance(error.get("message"), str)
            ):
                raise ProtocolError("Invalid App Server error response")
            if future is not None and not future.done():
                future.set_exception(RpcError(error["code"], error["message"], error.get("data")))

    def _fail(self, error: TransportError) -> None:
        if self._failure is not None:
            return
        self._failure = error
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        if not self._events.full():
            self._events.put_nowait(None)

    async def close(self) -> None:
        async with self._close_lock:
            self._closing = True
            writer = self._process.stdin
            assert writer is not None
            writer.close()
            try:
                await asyncio.wait_for(self._process.wait(), self._timeout)
            except (TimeoutError, asyncio.CancelledError) as exc:
                try:
                    self._process.kill()
                except ProcessLookupError:
                    pass
                await asyncio.wait_for(self._process.wait(), self._timeout)
                if isinstance(exc, asyncio.CancelledError):
                    raise
            finally:
                self._reader.cancel()
                await asyncio.gather(self._reader, return_exceptions=True)
                self._fail(TransportClosed("App Server transport closed"))
