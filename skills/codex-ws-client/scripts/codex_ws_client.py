from __future__ import annotations

import ast
import atexit
import argparse
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import inspect
import json
import math
import os
import random
import signal
import sys
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from time import monotonic
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import urlparse

import websockets
from websockets.exceptions import ConnectionClosed

DEFAULT_URI = "ws://127.0.0.1:8765"
DEFAULT_MODEL = "gpt-5.1-codex"
DEFAULT_UNLOAD_GRACE_PERIOD = 30 * 60
DEFAULT_WAIT_TURN_TIMEOUT = 300.0
DEFAULT_WAIT_TURN_POLL_INTERVAL = 1.0
APP_SERVER_OVERLOADED = -32001

EXIT_SUCCESS = 0
EXIT_TURN_FAILURE = 1
EXIT_BAD_ARGS = 2
EXIT_CONNECTION_FAILURE = 3
EXIT_TIMEOUT = 4
EXIT_PARSE_ERROR = 5
EXIT_SIGINT = 130


BOM = "﻿"
SANDBOX_CHOICES = ("read-only", "workspace-write", "danger-full-access")
APPROVAL_POLICY_CHOICES = ("untrusted", "on-request", "never")

_ndjson_file = None
_interactive_approvals_enabled = False


def open_ndjson(path: str) -> None:
    global _ndjson_file
    _ndjson_file = open(path, "a", encoding="utf-8")


def close_ndjson() -> None:
    global _ndjson_file
    if _ndjson_file:
        _ndjson_file.close()
        _ndjson_file = None


atexit.register(close_ndjson)


def write_ndjson(event_type: str, data: Any, turn_id: str = "") -> None:
    if _ndjson_file is None:
        return
    _ndjson_file.write(json.dumps({"type": event_type, "turn_id": turn_id, "data": data}, ensure_ascii=False) + "\n")
    _ndjson_file.flush()


def safe_print(*args: Any, **kwargs: Any) -> None:
    try:
        print(*args, **kwargs)
    except UnicodeEncodeError as exc:
        raise RuntimeError("Local stdout encoding failed while printing assistant output. Configure stdout for UTF-8.") from exc


def _codex_config_path() -> Path:
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        return Path(codex_home).expanduser() / "config.toml"
    return Path.home() / ".codex" / "config.toml"


def _strip_toml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escape = False
    for idx, char in enumerate(line):
        if in_double:
            if escape:
                escape = False
                continue
            if char == "\\":
                escape = True
                continue
            if char == '"':
                in_double = False
            continue
        if in_single:
            if char == "'":
                in_single = False
            continue
        if char == "#":
            return line[:idx]
        if char == '"':
            in_double = True
        elif char == "'":
            in_single = True
    return line


def _parse_codex_model_from_config(path: Path) -> str:
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return ""

    for raw_line in content.splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            break
        key, sep, value = line.partition("=")
        if key.strip() != "model" or not sep:
            continue
        value = value.strip()
        if not value:
            continue
        if value[:1] in {'"', "'"}:
            try:
                parsed = ast.literal_eval(value)
            except (SyntaxError, ValueError):
                continue
            if isinstance(parsed, str) and parsed.strip():
                return parsed.strip()
            continue
        return value.split()[0]
    return ""


def _find_git_root(start: Path) -> Path | None:
    current = start.resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _iter_project_config_paths(workspace_dir: Path) -> list[Path]:
    current = workspace_dir.resolve()
    root = _find_git_root(current) or current
    lineage: list[Path] = []
    while True:
        lineage.append(current)
        if current == root or current.parent == current:
            break
        current = current.parent
    configs: list[Path] = []
    for candidate in reversed(lineage):
        config = candidate / ".codex" / "config.toml"
        if config.exists():
            configs.append(config)
    return configs


def resolve_default_model(workspace_dir: Path | None = None) -> str:
    config_model = ""
    if workspace_dir is not None:
        for config_path in _iter_project_config_paths(workspace_dir):
            parsed = _parse_codex_model_from_config(config_path)
            if parsed:
                config_model = parsed
    if not config_model:
        config_model = _parse_codex_model_from_config(_codex_config_path())
    return config_model or DEFAULT_MODEL


def normalize_protocol_cwd(value: str | None) -> str | None:
    """Preserve a remote POSIX workspace when the client runs on Windows."""
    raw = str(value or "").strip()
    if not raw:
        return None
    if os.name == "nt" and raw.startswith("/"):
        return raw
    return str(Path(raw).resolve())


def prompt_choice(prompt: str, valid: set[str], default: str) -> str:
    while True:
        try:
            raw = input(prompt).strip().lower()
        except EOFError:
            return default
        except KeyboardInterrupt:
            print(file=sys.stderr)
            return default
        if not raw:
            return default
        if raw in valid:
            return raw
        print(f"Enter one of: {', '.join(sorted(valid))}", file=sys.stderr)


class CancelState:
    def __init__(self) -> None:
        self.active_turn_id: str = ""
        self.cancel_requested: bool = False

    def reset(self) -> None:
        self.active_turn_id = ""
        self.cancel_requested = False


_cancel = CancelState()


class ProtocolParseError(RuntimeError):
    """Raised when the server sends malformed JSON-RPC payloads."""


class ProtocolTransportError(ProtocolParseError):
    """Raised when the app-server transport closes before a response arrives."""


class BoundedProtocolError(ProtocolParseError):
    """Raised when the bounded one-request adapter must fail closed."""


class RpcError(RuntimeError):
    """Structured JSON-RPC error returned by the app-server."""

    def __init__(self, code: int, message: str, data: Any = None, method: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
        self.method = method

    @classmethod
    def from_payload(cls, payload: dict[str, Any], method: str = "") -> "RpcError":
        error = payload.get("error") or {}
        return cls(int(error.get("code", -32000)), str(error.get("message", "JSON-RPC request failed")), error.get("data"), method)

    @property
    def error_code(self) -> str:
        return {
            APP_SERVER_OVERLOADED: "app_server_overloaded",
            -32601: "method_not_found",
            -32602: "invalid_params",
            -32603: "internal_error",
        }.get(self.code, f"rpc_{self.code}")

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"code": self.code, "error_code": self.error_code, "message": self.message}
        if self.method:
            result["method"] = self.method
        if self.data is not None:
            result["data"] = self.data
        return result


class BoundedRpcError(RpcError):
    """Opt-in correlated RPC error; no automatic retry or connection close.

    Owner: maintained client. Additive public seam, retained until explicit
    retirement. Protocol/budget errors still fail closed.
    """
    @classmethod
    def from_payload(cls, payload: dict[str, Any], method: str = "") -> "BoundedRpcError":
        error = payload.get("error")
        if (not isinstance(error, dict) or type(error.get("code")) is not int
                or not isinstance(error.get("message"), str)
                or not set(error) <= {"code", "message", "data"}):
            raise BoundedProtocolError("malformed App Server RPC error")
        result = cls(error["code"], error["message"], error.get("data"), method)
        result.rpc_response = json.loads(json.dumps(payload))
        return result

    def to_dict(self) -> dict[str, Any]:
        return {**super().to_dict(), "rpc_response": self.rpc_response}


@dataclass(frozen=True)
class RetryConfig:
    attempts: int = 4
    base_delay: float = 0.25
    max_delay: float = 4.0
    jitter: float = 0.2


class TurnDeadline:
    """Overall deadline for a turn; per-message timeouts still cap each wait."""

    def __init__(self, seconds: float | None) -> None:
        self.deadline = None if seconds is None or seconds <= 0 else monotonic() + seconds

    @classmethod
    def from_absolute(cls, deadline: float) -> "TurnDeadline":
        result = cls.__new__(cls)
        result.deadline = deadline
        return result

    def remaining_timeout(self, per_wait_timeout: float | None) -> float | None:
        if self.deadline is None:
            return per_wait_timeout
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError()
        if per_wait_timeout is None:
            return remaining
        return min(per_wait_timeout, remaining)


class DeadlineBudget:
    """The minimum of several absolute deadlines, with no deadline renewal."""

    def __init__(self, *deadlines: TurnDeadline) -> None:
        self.deadlines = tuple(deadlines)

    def remaining_timeout(self, per_wait_timeout: float | None) -> float | None:
        remaining = [deadline.remaining_timeout(None) for deadline in self.deadlines]
        if not remaining:
            return per_wait_timeout
        minimum = min(remaining)
        if per_wait_timeout is None:
            return minimum
        return min(per_wait_timeout, minimum)


def is_server_request(message: dict[str, Any]) -> bool:
    return "id" in message and "method" in message and "result" not in message and "error" not in message


def is_notification(message: dict[str, Any]) -> bool:
    return "method" in message and "id" not in message and "result" not in message and "error" not in message


def _same_response_id(expected: str | int, actual: Any) -> bool:
    return type(actual) is type(expected) and actual == expected


CoreMessageHandler = Callable[[Any, dict[str, Any], int], Awaitable[bool]]


class JsonRpcCore:
    """Shared framing, parsing, correlation, and interleaving mechanics."""

    def __init__(
        self,
        ws: Any,
        *,
        pending_messages: deque[dict[str, Any]] | None = None,
        max_frame_bytes: int | None = None,
        max_total_bytes: int | None = None,
        trace: bool = True,
    ) -> None:
        self.ws = ws
        self.pending_messages = pending_messages
        self.max_frame_bytes = max_frame_bytes
        self.max_total_bytes = max_total_bytes
        self.trace = trace
        self.total_bytes = 0

    def _record_frame(self, raw: str | bytes) -> None:
        frame_bytes = raw if isinstance(raw, bytes) else raw.encode("utf-8")
        if self.max_frame_bytes is not None and len(frame_bytes) > self.max_frame_bytes:
            raise BoundedProtocolError("App Server frame limit exceeded")
        if self.max_total_bytes is not None and self.total_bytes + len(frame_bytes) > self.max_total_bytes:
            raise BoundedProtocolError("App Server aggregate byte limit exceeded")
        self.total_bytes += len(frame_bytes)

    async def send_json(self, payload: dict[str, Any], deadline: Any = None) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self._record_frame(raw)
        wait_timeout = deadline.remaining_timeout(None) if deadline else None
        if wait_timeout is not None and wait_timeout <= 0:
            raise asyncio.TimeoutError()
        await asyncio.wait_for(self.ws.send(raw), timeout=wait_timeout)
        if self.trace:
            write_ndjson("send", payload)

    async def send_notification(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        deadline: Any = None,
        include_jsonrpc: bool = True,
    ) -> None:
        payload: dict[str, Any] = {"method": method}
        if include_jsonrpc:
            payload["jsonrpc"] = "2.0"
        if params is not None:
            payload["params"] = dict(params)
        await self.send_json(payload, deadline)

    async def receive_json(self, timeout: float | None, deadline: Any = None) -> dict[str, Any]:
        wait_timeout = deadline.remaining_timeout(timeout) if deadline else timeout
        if wait_timeout is not None and wait_timeout <= 0:
            raise asyncio.TimeoutError()
        try:
            raw = await asyncio.wait_for(self.ws.recv(), timeout=wait_timeout)
        except asyncio.TimeoutError:
            raise
        except ConnectionClosed:
            # Preserve the transport exception so callers can distinguish a
            # lost connection from malformed JSON.  The outer client owns the
            # connection and can still emit the operation context it has.
            raise
        except (ConnectionError, OSError) as exc:
            raise ProtocolTransportError("App Server transport closed") from exc
        if not isinstance(raw, (str, bytes)):
            raise ProtocolParseError("App Server frame has an invalid type")
        self._record_frame(raw)
        try:
            message = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProtocolParseError("App Server frame is not valid JSON") from exc
        if not isinstance(message, dict):
            raise ProtocolParseError("App Server message is not an object")
        if self.trace:
            params = message.get("params")
            turn_id = params.get("turnId", "") if isinstance(params, Mapping) else ""
            write_ndjson("recv", message, turn_id)
        return message

    async def next_message(self, timeout: float | None, deadline: Any = None) -> dict[str, Any]:
        if self.pending_messages:
            return self.pending_messages.popleft()
        return await self.receive_json(timeout, deadline)

    async def request_once(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        request_id: str | int,
        timeout: float | None,
        deadline: Any = None,
        handle_server_request: CoreMessageHandler | None = None,
        handle_notification: CoreMessageHandler | None = None,
        verbosity: int = 0,
        buffer_unmatched: bool = True,
        strict_response: bool = False,
        error_factory: Callable[[str], Exception] | None = None,
        include_jsonrpc: bool = True,
        rpc_error_factory: Callable[[dict[str, Any], str], Exception] | None = None,
    ) -> Any:
        payload: dict[str, Any] = {"id": request_id, "method": method, "params": dict(params)}
        if include_jsonrpc:
            payload["jsonrpc"] = "2.0"
        await self.send_json(payload, deadline)

        async def process(message: dict[str, Any]) -> tuple[bool, Any]:
            if handle_server_request is not None and await handle_server_request(self.ws, message, verbosity):
                return False, None
            if is_notification(message) and handle_notification is not None:
                if await handle_notification(self.ws, message, verbosity):
                    return False, None
            if strict_response and is_server_request(message):
                raise BoundedProtocolError("App Server server-request messages are not supported")
            if strict_response and "method" in message:
                raise BoundedProtocolError("App Server response/request hybrid is invalid")
            if "id" in message and _same_response_id(request_id, message.get("id")):
                has_result = "result" in message
                has_error = "error" in message
                if strict_response and has_result == has_error:
                    raise BoundedProtocolError("App Server response must contain exactly one result or error")
                if has_error:
                    if rpc_error_factory is not None:
                        raise rpc_error_factory(message, method)
                    if error_factory is not None:
                        raise error_factory("App Server returned an error response")
                    raise RpcError.from_payload(message, method)
                if strict_response and not has_result:
                    raise BoundedProtocolError("App Server response has no result")
                return True, message.get("result", {})
            if not buffer_unmatched and "method" in message and "id" in message:
                raise BoundedProtocolError("App Server server-request messages are not supported")
            if buffer_unmatched and self.pending_messages is not None:
                self.pending_messages.append(message)
                return False, None
            raise BoundedProtocolError("App Server response id did not correlate")

        if self.pending_messages:
            pending_count = len(self.pending_messages)
            for _ in range(pending_count):
                matched, result = await process(self.pending_messages.popleft())
                if matched:
                    return result
        while True:
            matched, result = await process(await self.receive_json(timeout, deadline))
            if matched:
                return result


_SOURCE_SERVER_NOTIFICATION_METHODS = frozenset(
    {
        "account/login/completed",
        "account/gatewayOAuth/changed",
        "account/rateLimits/updated",
        "account/updated",
        "app/list/updated",
        "autoApprovalReview/strictReviewRequired",
        "command/exec/outputDelta",
        "configWarning",
        "deprecationNotice",
        "error",
        "externalAgentConfig/import/completed",
        "externalAgentConfig/import/progress",
        "fs/changed",
        "fuzzyFileSearch/sessionCompleted",
        "fuzzyFileSearch/sessionUpdated",
        "guardianWarning",
        "hook/completed",
        "hook/started",
        "item/agentMessage/delta",
        "item/autoApprovalReview/completed",
        "item/autoApprovalReview/started",
        "item/commandExecution/outputDelta",
        "item/commandExecution/terminalInteraction",
        "item/completed",
        "item/fileChange/outputDelta",
        "item/fileChange/patchUpdated",
        "item/mcpToolCall/progress",
        "item/plan/delta",
        "item/reasoning/summaryPartAdded",
        "item/reasoning/summaryTextDelta",
        "item/reasoning/textDelta",
        "item/started",
        "mcpServer/event/stream/notification",
        "mcpServer/oauthLogin/completed",
        "mcpServer/startupStatus/updated",
        "model/rerouted",
        "model/safetyBuffering/updated",
        "model/verification",
        "modelProvider/authRecoveryCompleted",
        "modelProvider/authRecoveryStarted",
        "process/exited",
        "process/outputDelta",
        "project/changed",
        "rawResponse/completed",
        "rawResponseItem/completed",
        "remoteControl/status/changed",
        "serverRequest/resolved",
        "skills/changed",
        "thread/archived",
        "thread/attachment/updated",
        "thread/closed",
        "thread/compacted",
        "thread/deleted",
        "thread/environment/connected",
        "thread/environment/disconnected",
        "thread/goal/cleared",
        "thread/goal/updated",
        "thread/name/updated",
        "thread/prediction/updated",
        "thread/project/updated",
        "thread/queue/changed",
        "thread/readState/changed",
        "thread/realtime/closed",
        "thread/realtime/error",
        "thread/realtime/item/completed",
        "thread/realtime/item/started",
        "thread/realtime/item/transcript/delta",
        "thread/realtime/itemAdded",
        "thread/realtime/outputAudio/delta",
        "thread/realtime/sdp",
        "thread/realtime/started",
        "thread/realtime/transcript/delta",
        "thread/realtime/transcript/done",
        "thread/reverted",
        "thread/sample/textDelta",
        "thread/search/partial",
        "thread/section/changed",
        "thread/settings/updated",
        "thread/started",
        "thread/status/changed",
        "thread/tokenUsage/updated",
        "thread/unarchived",
        "turn/completed",
        "turn/diff/updated",
        "turn/moderationMetadata",
        "turn/plan/updated",
        "turn/started",
        "warning",
        "windows/worldWritableWarning",
        "windowsSandbox/setupCompleted",
    }
)


@dataclass(frozen=True)
class ServerNotificationEnvelope:
    """The source-defined flattened app-server notification envelope.

    The current protocol serializes ``method`` and ``params`` at the top level
    and optionally adds ``emittedAtMs``.  The raw mapping is intentionally not
    retained by the bounded adapter's result object.
    """

    method: str
    params: Mapping[str, Any]
    emitted_at_ms: int | None = None


@dataclass(frozen=True)
class NotificationObservation:
    """A caller-approved, sanitized notification classification."""

    method: str
    classification: str

    def __post_init__(self) -> None:
        if not isinstance(self.method, str) or not self.method:
            raise ValueError("notification observation method must be non-empty")
        if (
            not isinstance(self.classification, str)
            or not self.classification
            or len(self.classification) > 64
            or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._/-" for char in self.classification)
        ):
            raise ValueError("notification observation classification must be a short safe token")


NotificationValidator = Callable[[ServerNotificationEnvelope], NotificationObservation]


def parse_server_notification_envelope(message: Mapping[str, Any]) -> ServerNotificationEnvelope:
    """Validate the current source/schema notification envelope.

    This intentionally validates only the shared wire shape.  Notification
    parameter policy belongs to the caller-supplied validator.
    """

    if not isinstance(message, Mapping):
        raise BoundedProtocolError("server notification is not an object")
    if set(message) - {"method", "params", "emittedAtMs"}:
        raise BoundedProtocolError("server notification has unexpected fields")
    method = message.get("method")
    if not isinstance(method, str) or not method:
        raise BoundedProtocolError("server notification method is invalid")
    if method not in _SOURCE_SERVER_NOTIFICATION_METHODS:
        raise BoundedProtocolError("unknown App Server notification")
    params = message.get("params")
    if not isinstance(params, Mapping):
        raise BoundedProtocolError("server notification params are invalid")
    emitted_at_ms = message.get("emittedAtMs")
    if emitted_at_ms is not None and (
        isinstance(emitted_at_ms, bool)
        or not isinstance(emitted_at_ms, int)
        or not -(2**63) <= emitted_at_ms <= 2**63 - 1
    ):
        raise BoundedProtocolError("server notification timestamp is invalid")
    return ServerNotificationEnvelope(method, params, emitted_at_ms)


@dataclass(frozen=True)
class BoundedClientProfile:
    """Explicit transport limits for one bounded App Server connection.

    ``collect`` retains sanitized observations under a connection-wide count
    cap. Opt-in ``drain`` validates notifications without collecting them or
    applying lifetime count or aggregate-byte caps; finite time and per-frame
    byte limits still apply.
    """

    uri: str
    attempt_timeout: float = 60.0
    connect_timeout: float = 10.0
    request_timeout: float = 30.0
    close_timeout: float = 2.0
    max_frame_bytes: int = 1_048_576
    max_total_bytes: int = 8_000_000
    max_notifications: int = 8
    headers: Mapping[str, str] = field(default_factory=dict, repr=False, compare=False)
    notification_validator: NotificationValidator | None = field(default=None, repr=False, compare=False)
    known_notification_methods: frozenset[str] = field(
        default=_SOURCE_SERVER_NOTIFICATION_METHODS, repr=False, compare=False
    )
    preserve_rpc_errors: bool = False
    notification_mode: str = "collect"

    def __post_init__(self) -> None:
        if not isinstance(self.notification_mode, str) or self.notification_mode not in ("collect", "drain"):
            raise ValueError("notification_mode must be collect or drain")
        if type(self.preserve_rpc_errors) is not bool:
            raise ValueError("preserve_rpc_errors must be boolean")
        parsed = urlparse(self.uri)
        if parsed.scheme not in {"ws", "wss"} or not parsed.netloc:
            raise ValueError("uri must be an absolute ws:// or wss:// endpoint")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("uri must not contain credentials; use explicit headers")
        for name in ("attempt_timeout", "connect_timeout", "request_timeout", "close_timeout"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a finite positive number")
        for name in ("max_frame_bytes", "max_total_bytes", "max_notifications"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_total_bytes < self.max_frame_bytes:
            raise ValueError("max_total_bytes must be at least max_frame_bytes")
        if self.notification_validator is not None and not callable(self.notification_validator):
            raise ValueError("notification_validator must be callable")
        object.__setattr__(self, "headers", dict(self.headers))
        object.__setattr__(self, "known_notification_methods", frozenset(self.known_notification_methods))


@dataclass(frozen=True)
class BoundedRequestResult:
    """Correlated response plus sanitized interleaved notifications."""

    result: Any
    notifications: tuple[NotificationObservation, ...]


class BoundedAppServerClient:
    """One-shot, fail-closed App Server adapter for non-conversational callers.

    Unlike :class:`ProtocolClient`, this class never retries, buffers unrelated
    messages, invokes server-request handlers, writes NDJSON, or retains raw
    notifications.  The caller supplies the JSON-RPC request id and a narrow
    notification validator.
    """

    def __init__(self, profile: BoundedClientProfile, ws: Any, *, attempt_deadline: TurnDeadline | None = None) -> None:
        self.profile = profile
        self.ws = ws
        self._core = JsonRpcCore(
            ws,
            max_frame_bytes=profile.max_frame_bytes,
            # Drain mode bounds individual frames and time, not lifetime traffic.
            max_total_bytes=profile.max_total_bytes if profile.notification_mode == "collect" else None,
            trace=False,
        )
        self._closed = False
        # IDs are reserved before a frame is sent.  A duplicate must never be
        # allowed to reach the transport, even when RPC errors are normalized
        # instead of preserved.
        self._reserved_request_ids: set[str | int] = set()
        self._attempt_deadline = attempt_deadline or TurnDeadline(profile.attempt_timeout)
        self._notification_count = 0

    @classmethod
    async def connect(cls, profile: BoundedClientProfile) -> "BoundedAppServerClient":
        attempt_deadline = TurnDeadline(profile.attempt_timeout)
        connect_budget = DeadlineBudget(attempt_deadline, TurnDeadline(profile.connect_timeout))
        try:
            async with asyncio.timeout(connect_budget.remaining_timeout(None)):
                kwargs: dict[str, Any] = {"max_size": profile.max_frame_bytes}
                kwargs["proxy"] = None
                if profile.headers:
                    kwargs["additional_headers"] = dict(profile.headers)
                ws = await websockets.connect(profile.uri, **kwargs)
        except asyncio.TimeoutError:
            raise BoundedProtocolError("bounded App Server connection timed out") from None
        except Exception:
            raise BoundedProtocolError("bounded App Server connection failed") from None
        return cls(profile, ws, attempt_deadline=attempt_deadline)

    async def __aenter__(self) -> "BoundedAppServerClient":
        return self

    async def __aexit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        await self.close()

    def _budget(self, deadline: float | None = None) -> DeadlineBudget:
        deadlines = [self._attempt_deadline, TurnDeadline(self.profile.request_timeout)]
        if deadline is not None:
            deadlines.append(TurnDeadline.from_absolute(deadline))
        return DeadlineBudget(*deadlines)

    def _abort_transport(self) -> None:
        transport = getattr(self.ws, "transport", None)
        abort = getattr(transport, "abort", None)
        if callable(abort):
            try:
                abort()
            except Exception:
                pass
            return
        fail_connection = getattr(self.ws, "fail_connection", None)
        if callable(fail_connection):
            try:
                fail_connection()
            except Exception:
                pass
            return
        transport_close = getattr(transport, "close", None)
        if callable(transport_close):
            try:
                transport_close()
            except Exception:
                pass

    async def _close_after_cancellation(self) -> None:
        self._closed = True
        self._abort_transport()

    async def _handle_bounded_notification(
        self,
        _ws: Any,
        message: dict[str, Any],
        _verbosity: int,
        notifications: list[NotificationObservation] | None,
    ) -> bool:
        envelope = parse_server_notification_envelope(message)
        if envelope.method not in self.profile.known_notification_methods:
            raise BoundedProtocolError("unknown App Server notification")
        if self.profile.notification_mode == "collect":
            if self._notification_count >= self.profile.max_notifications:
                raise BoundedProtocolError("App Server notification limit exceeded")
            self._notification_count += 1
        validator = self.profile.notification_validator
        if validator is None:
            raise BoundedProtocolError("App Server notification was not admitted")
        try:
            observation = validator(envelope)
        except BoundedProtocolError:
            raise
        except Exception:
            raise BoundedProtocolError("App Server notification was rejected") from None
        if not isinstance(observation, NotificationObservation) or observation.method != envelope.method:
            raise BoundedProtocolError("notification validator returned an invalid observation")
        if notifications is not None:
            notifications.append(observation)
        return True

    async def send_initialized(self, *, deadline: float | None = None) -> None:
        if self._closed:
            raise BoundedProtocolError("bounded App Server client is closed")
        budget = self._budget(deadline)
        try:
            await self._core.send_notification("initialized", deadline=budget, include_jsonrpc=False)
        except asyncio.CancelledError:
            await self._close_after_cancellation()
            raise
        except Exception:
            await self.close(budget)
            raise

    async def initialize(
        self,
        *,
        request_id: str | int = 0,
        params: Mapping[str, Any] | None = None,
        deadline: float | None = None,
    ) -> BoundedRequestResult:
        init_params = dict(
            params
            or {
                "clientInfo": {"name": "codex-ws-client", "title": "Codex WS Client", "version": "0.5"},
                "capabilities": {"experimentalApi": True},
            }
        )
        result = await self.request("initialize", init_params, request_id=request_id, deadline=deadline)
        await self.send_initialized(deadline=deadline)
        return result

    async def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        request_id: str | int,
        deadline: float | None = None,
    ) -> BoundedRequestResult:
        if self._closed:
            raise BoundedProtocolError("bounded App Server client is closed")
        if not isinstance(method, str) or not method:
            raise ValueError("method must be a non-empty string")
        if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
            raise ValueError("request_id must be a string or integer")
        if params is not None and not isinstance(params, Mapping):
            raise ValueError("params must be an object")
        if deadline is not None and (
            not isinstance(deadline, (int, float))
            or isinstance(deadline, bool)
            or not math.isfinite(deadline)
            or deadline <= 0
        ):
            raise ValueError("deadline must be a finite positive number")
        budget = self._budget(deadline)
        notifications: list[NotificationObservation] | None = (
            [] if self.profile.notification_mode == "collect" else None
        )
        try:
            if request_id in self._reserved_request_ids:
                raise BoundedProtocolError("duplicate App Server response id")
            self._reserved_request_ids.add(request_id)
            result = await self._core.request_once(
                method,
                dict(params or {}),
                request_id=request_id,
                timeout=None,
                deadline=budget,
                handle_notification=lambda ws, message, verbosity: self._handle_bounded_notification(
                    ws, message, verbosity, notifications
                ),
                buffer_unmatched=False,
                strict_response=True,
                error_factory=lambda _message: BoundedProtocolError("App Server returned an error response"),
                rpc_error_factory=BoundedRpcError.from_payload if self.profile.preserve_rpc_errors else None,
                include_jsonrpc=False,
            )
            return BoundedRequestResult(result, tuple(notifications) if notifications is not None else ())
        except BoundedRpcError:
            raise
        except asyncio.CancelledError:
            await self._close_after_cancellation()
            raise
        except asyncio.TimeoutError:
            await self.close(budget)
            raise BoundedProtocolError("bounded App Server request deadline exceeded") from None
        except BoundedProtocolError:
            await self.close(budget)
            raise
        except Exception:
            await self.close(budget)
            raise BoundedProtocolError("bounded App Server request failed") from None

    async def close(self, deadline: Any = None) -> None:
        if self._closed:
            return
        self._closed = True
        timeout = self.profile.close_timeout
        budget = deadline or DeadlineBudget(self._attempt_deadline)
        if timeout <= 0:
            return
        try:
            timeout = budget.remaining_timeout(timeout) or 0
            if timeout <= 0:
                self._abort_transport()
                return
            await asyncio.wait_for(self.ws.close(), timeout=timeout)
        except asyncio.CancelledError:
            self._abort_transport()
            raise
        except Exception:
            self._abort_transport()


@asynccontextmanager
async def open_bounded_client(profile: BoundedClientProfile):
    """Open exactly one bounded connection and always close it on exit."""

    client = await BoundedAppServerClient.connect(profile)
    try:
        yield client
    finally:
        await client.close()


ServerRequestHandler = Callable[[Any, dict[str, Any], int], Awaitable[bool]]


async def _noop_request_handler(_ws: Any, _message: dict[str, Any], _verbosity: int = 0) -> bool:
    return False


async def _noop_notification_handler(_ws: Any, _message: dict[str, Any], _verbosity: int = 0) -> bool:
    return False


NotificationHandler = Callable[[Any, dict[str, Any], int], Awaitable[bool]]


class ProtocolClient:
    def __init__(
        self,
        ws: Any,
        *,
        pending_messages: deque[dict[str, Any]] | None = None,
        handle_server_request: ServerRequestHandler = _noop_request_handler,
        handle_notification: NotificationHandler = _noop_notification_handler,
        verbosity: int = 0,
        retry: RetryConfig = RetryConfig(),
    ) -> None:
        self.ws = ws
        self.pending_messages = pending_messages if pending_messages is not None else deque()
        self.handle_server_request = handle_server_request
        self.handle_notification = handle_notification
        self.verbosity = verbosity
        self.retry = retry
        self._core = JsonRpcCore(ws, pending_messages=self.pending_messages, trace=True)

    async def _recv_ws_json(self, timeout: float | None, deadline: TurnDeadline | None = None) -> dict[str, Any]:
        return await self._core.receive_json(timeout, deadline)

    async def recv_json(self, timeout: float | None, deadline: TurnDeadline | None = None) -> dict[str, Any]:
        while True:
            msg = await self._core.next_message(timeout, deadline)
            if await self.handle_server_request(self.ws, msg, self.verbosity):
                continue
            if is_notification(msg) and await self.handle_notification(self.ws, msg, self.verbosity):
                continue
            return msg

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        deadline: TurnDeadline | None = None,
        retry_overload: bool = True,
    ) -> dict[str, Any]:
        attempts = self.retry.attempts if retry_overload else 1
        for attempt in range(attempts):
            try:
                return await self._request_once(method, params or {}, timeout, deadline)
            except RpcError as exc:
                if exc.code != APP_SERVER_OVERLOADED or attempt >= attempts - 1:
                    raise
                delay = min(self.retry.max_delay, self.retry.base_delay * (2**attempt))
                wait = delay + delay * self.retry.jitter * random.random()
                await asyncio.sleep(deadline.remaining_timeout(wait) if deadline else wait)
        raise RuntimeError("unreachable retry state")

    async def _request_once(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float | None,
        deadline: TurnDeadline | None,
    ) -> dict[str, Any]:
        req_id = str(uuid.uuid4())
        return await self._core.request_once(
            method,
            params,
            request_id=req_id,
            timeout=timeout,
            deadline=deadline,
            handle_server_request=self.handle_server_request,
            handle_notification=self.handle_notification,
            verbosity=self.verbosity,
            buffer_unmatched=True,
            strict_response=False,
        )

    async def initialize(self, timeout: float | None) -> None:
        await self.request(
            "initialize",
            {"clientInfo": {"name": "codex-ws-client", "title": "Codex WS Client", "version": "0.5"}, "capabilities": {"experimentalApi": True}},
            timeout=timeout,
        )
        await self._core.send_notification("initialized", {}, include_jsonrpc=True)

    async def start_thread(self, params: dict[str, Any], timeout: float | None) -> dict[str, Any]:
        return await self.request("thread/start", params, timeout=timeout)

    async def create_project(self, params: dict[str, Any], timeout: float | None) -> dict[str, Any]:
        """Create or recover one project through the server idempotency key."""
        return await self.request("project/create", params, timeout=timeout, retry_overload=False)

    async def import_project(self, params: dict[str, Any], timeout: float | None) -> dict[str, Any]:
        """Import a project and atomically attach its existing threads."""
        return await self.request("project/import", params, timeout=timeout, retry_overload=False)

    async def resume_thread(self, params: dict[str, Any], timeout: float | None) -> dict[str, Any]:
        return await self.request("thread/resume", params, timeout=timeout)

    async def interrupt_turn(self, thread_id: str, turn_id: str, timeout: float | None = None) -> dict[str, Any]:
        return await self.request(
            "turn/interrupt",
            {"threadId": thread_id, "turnId": turn_id},
            timeout=timeout,
            retry_overload=False,
        )

    async def steer_turn(self, thread_id: str, turn_id: str, prompt: str, timeout: float | None = None) -> dict[str, Any]:
        """Submit input to the specified active turn without starting another turn.

        ``expectedTurnId`` is an app-server precondition.  In particular, this
        method does not resume the thread or issue ``turn/start``: a stale
        caller cannot accidentally steer a newer active turn.
        """
        return await self.request(
            "turn/steer",
            {
                "threadId": thread_id,
                "expectedTurnId": turn_id,
                "input": [{"type": "text", "text": prompt}],
            },
            timeout=timeout,
            retry_overload=False,
        )

    async def unsubscribe_thread(self, thread_id: str, timeout: float | None = None) -> dict[str, Any]:
        return await self.request("thread/unsubscribe", {"threadId": thread_id}, timeout=timeout)

    async def _wait_for_thread_notification(
        self, method: str, thread_id: str, timeout: float | None = None
    ) -> dict[str, Any]:
        while True:
            message = await self.recv_json(timeout)
            if message.get("method") != method:
                continue
            if message.get("params", {}).get("threadId") != thread_id:
                continue
            return message

    async def archive_thread(self, thread_id: str, timeout: float | None = None) -> dict[str, Any]:
        """Archive a durably recorded thread and capture its confirmation notification."""
        result = await self.request("thread/archive", {"threadId": thread_id}, timeout=timeout)
        notification = await self._wait_for_thread_notification("thread/archived", thread_id, timeout)
        return {"thread_id": thread_id, "archive_result": result, "archived_notification": notification}

    async def unarchive_thread(self, thread_id: str, timeout: float | None = None) -> dict[str, Any]:
        """Restore an archived thread at the explicit operator's request."""
        return await self.request("thread/unarchive", {"threadId": thread_id}, timeout=timeout)

    async def delete_thread(self, thread_id: str, timeout: float | None = None) -> dict[str, Any]:
        """Permanently delete a server-side thread log; never used by routine cleanup."""
        return await self.request("thread/delete", {"threadId": thread_id}, timeout=timeout)

    async def clean_background_terminals(self, thread_id: str, timeout: float | None = None) -> dict[str, Any]:
        return await self.request("thread/backgroundTerminals/clean", {"threadId": thread_id}, timeout=timeout)

    async def terminate_background_terminal(
        self, thread_id: str, process_id: str, timeout: float | None = None
    ) -> dict[str, Any]:
        return await self.request(
            "thread/backgroundTerminals/terminate",
            {"threadId": thread_id, "processId": process_id},
            timeout=timeout,
        )

    async def close(self) -> None:
        close = getattr(self.ws, "close", None)
        if close is None:
            return
        result = close()
        if inspect.isawaitable(result):
            await result

    async def read_thread(
        self,
        thread_id: str,
        timeout: float | None,
        *,
        include_turns: bool = False,
        deadline: TurnDeadline | None = None,
    ) -> dict[str, Any]:
        return await self.request(
            "thread/read",
            {"threadId": thread_id, "includeTurns": include_turns},
            timeout=timeout,
            deadline=deadline,
        )

    async def list_loaded_threads(self, timeout: float | None) -> dict[str, Any]:
        return await self.request("thread/loaded/list", {}, timeout=timeout)

    async def list_thread_items(
        self,
        thread_id: str,
        timeout: float | None,
        *,
        cursor: str = "",
        limit: int = 50,
        turn_id: str = "",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"threadId": thread_id, "limit": limit}
        if cursor:
            params["cursor"] = cursor
        if turn_id:
            params["turnId"] = turn_id
        return await self.request("thread/items/list", params, timeout=timeout)

    async def list_thread_turns(
        self,
        thread_id: str,
        timeout: float | None,
        *,
        cursor: str = "",
        limit: int = 50,
        sort_direction: str = "desc",
        items_view: str = "summary",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"threadId": thread_id, "limit": limit}
        if cursor:
            params["cursor"] = cursor
        if sort_direction:
            params["sortDirection"] = sort_direction
        if items_view:
            params["itemsView"] = items_view
        return await self.request("thread/turns/list", params, timeout=timeout)

    async def list_threads(
        self,
        timeout: float | None,
        *,
        cursor: str = "",
        limit: int = 50,
        sort_key: str = "updated_at",
        sort_direction: str = "desc",
        cwd: str | list[str] = "",
        title: str = "",
        model_providers: list[str] | None = None,
        source_kinds: list[str] | None = None,
        archived: bool | None = None,
        use_state_db_only: bool | None = None,
        parent_thread_id: str = "",
        ancestor_thread_id: str = "",
        updated_after: str = "",
        updated_before: str = "",
        section_id: str = "",
        deadline: TurnDeadline | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"sortKey": sort_key, "sortDirection": sort_direction, "limit": limit}
        if section_id:
            params["sectionId"] = section_id
        if cursor:
            params["cursor"] = cursor
        if cwd:
            params["cwd"] = cwd
        if title:
            params["searchTerm"] = title
        if model_providers:
            params["modelProviders"] = model_providers
        if source_kinds:
            params["sourceKinds"] = source_kinds
        if archived is not None:
            params["archived"] = archived
        if use_state_db_only is not None:
            params["useStateDbOnly"] = use_state_db_only
        if parent_thread_id:
            params["parentThreadId"] = parent_thread_id
        if ancestor_thread_id:
            params["ancestorThreadId"] = ancestor_thread_id
        response = await self.request("thread/list", params, timeout=timeout, deadline=deadline)
        threads = list(response.get("data", []))

        def _as_number(value: Any) -> float | None:
            if isinstance(value, (int, float)):
                return float(value)
            if isinstance(value, str):
                try:
                    return float(value)
                except ValueError:
                    return None
            return None

        def _as_string(value: Any) -> str | None:
            return value if isinstance(value, str) else None

        if updated_after or updated_before:
            filtered: list[dict[str, Any]] = []
            for thread in threads:
                updated_at = thread.get("updatedAt")
                if updated_at is None:
                    continue
                if isinstance(updated_at, (int, float)):
                    lower = _as_number(updated_after)
                    upper = _as_number(updated_before)
                    value = float(updated_at)
                    if lower is not None and value < lower:
                        continue
                    if upper is not None and value > upper:
                        continue
                else:
                    lower = _as_string(updated_after)
                    upper = _as_string(updated_before)
                    value = str(updated_at)
                    if lower is not None and value < lower:
                        continue
                    if upper is not None and value > upper:
                        continue
                filtered.append(thread)
            response["data"] = filtered
        return response

    async def search_threads(self, timeout: float | None, **filters: Any) -> dict[str, Any]:
        """Search ordinary and section-scoped lists, deduplicating actual task IDs.

        Some servers omit empty-preview tasks from ordinary listing. Section
        queries recover those tasks without changing them. Empty-preview tasks
        outside any section may still be omitted by the server.
        """
        if filters.get("cursor"):
            raise ValueError("Section-aware search requires an initial search, not a list cursor")
        filters = {k: v for k, v in filters.items() if k != "cursor"}
        deadline = TurnDeadline(timeout)
        remaining_pages = 100

        async def pages(method: str, section_id: str = "") -> list[dict[str, Any]]:
            nonlocal remaining_pages
            cursor = ""
            seen: set[str] = set()
            rows: list[dict[str, Any]] = []
            while True:
                if remaining_pages <= 0:
                    raise ValueError("Task search page budget exceeded; results are incomplete")
                remaining_pages -= 1
                if method == "threadSection/list":
                    params: dict[str, Any] = {"limit": 100}
                    if cursor:
                        params["cursor"] = cursor
                    page = await self.request(method, params, timeout=None, deadline=deadline)
                else:
                    page = await self.list_threads(
                        None,
                        **filters,
                        cursor=cursor,
                        section_id=section_id,
                        deadline=deadline,
                    )
                rows.extend(page["data"])
                cursor = page.get("nextCursor")
                if not cursor:
                    return rows
                if cursor in seen:
                    raise ValueError("Task search repeated a cursor; results are incomplete")
                seen.add(cursor)

        matches = {row["id"]: row for row in await pages("thread/list")}
        sections = {row["id"] for row in await pages("threadSection/list")}
        for section_id in sorted(sections):
            for row in await pages("thread/list", section_id):
                matches[row["id"]] = row
        return {"data": list(matches.values()), "nextCursor": None,
                "coverage": "ordinary_and_section_scoped",
                "limitation": "The server may omit unsectioned tasks with empty previews."}

    async def list_background_terminals(
        self, thread_id: str, timeout: float | None, *, cursor: str = "", limit: int = 50
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"threadId": thread_id, "limit": limit}
        if cursor:
            params["cursor"] = cursor
        return await self.request("thread/backgroundTerminals/list", params, timeout=timeout)

    async def set_thread_name(self, thread_id: str, name: str, timeout: float | None) -> dict[str, Any]:
        return await self.request("thread/name/set", {"threadId": thread_id, "name": name}, timeout=timeout)


def _message_phase(value: Mapping[str, Any] | None) -> str | None:
    if not isinstance(value, Mapping):
        return None
    phase = value.get("phase")
    return phase if isinstance(phase, str) and phase else None


def _message_item_id(params: Mapping[str, Any] | None = None, item: Mapping[str, Any] | None = None) -> str | None:
    for source, keys in (
        (item, ("id", "itemId", "item_id")),
        (params, ("itemId", "item_id")),
    ):
        if isinstance(source, Mapping):
            for key in keys:
                value = source.get(key)
                if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value):
                    return str(value)
    return None


class AgentMessageAccumulator:
    """Reconstruct agent messages while treating completed items as authoritative."""

    def __init__(self) -> None:
        self._entries: list[dict[str, Any]] = []
        self._by_id: dict[str, dict[str, Any]] = {}
        self._anonymous_counter = 0

    def _entry(self, item_id: str | None, phase: str | None) -> dict[str, Any]:
        if item_id is None:
            for candidate in reversed(self._entries):
                if candidate.get("anonymous") and not candidate.get("completed"):
                    if phase and not candidate.get("phase"):
                        candidate["phase"] = phase
                    return candidate
            self._anonymous_counter += 1
            item_id = f"anonymous-{self._anonymous_counter}"
            anonymous = True
        else:
            anonymous = False
        entry = self._by_id.get(item_id)
        if entry is None:
            entry = {
                "id": item_id,
                "phase": phase,
                "delta": "",
                "completed_text": None,
                "completed": False,
                "anonymous": anonymous,
            }
            self._entries.append(entry)
            self._by_id[item_id] = entry
        elif phase and not entry.get("phase"):
            entry["phase"] = phase
        return entry

    def add_delta(self, delta: str, *, item_id: str | None = None, phase: str | None = None) -> None:
        if not isinstance(delta, str):
            return
        entry = self._entry(item_id, phase)
        entry["delta"] += delta

    def complete(self, item: Mapping[str, Any], *, item_id: str | None = None, phase: str | None = None) -> None:
        resolved_id = item_id or _message_item_id(item=item)
        if resolved_id is None:
            for candidate in reversed(self._entries):
                if not candidate.get("completed"):
                    resolved_id = str(candidate["id"])
                    break
        text = item.get("text")
        entry = self._entry(resolved_id, phase or _message_phase(item))
        if isinstance(text, str):
            entry["completed_text"] = text
        entry["completed"] = True

    def normalized(self) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        for entry in self._entries:
            text = entry["completed_text"] if entry["completed_text"] is not None else entry["delta"]
            if not isinstance(text, str):
                continue
            messages.append({
                "id": entry["id"],
                **({"phase": entry["phase"]} if entry.get("phase") else {}),
                "text": text,
            })
        explicit_final = [item for item in messages if item.get("phase") == "final_answer"]
        selected = (
            [item for item in messages if item.get("phase") in {None, "final_answer"}]
            if explicit_final
            else messages
        )
        commentary = "".join(item["text"] for item in messages if item.get("phase") == "commentary")
        return {
            "text": "".join(item["text"] for item in selected).strip(),
            "commentary": commentary.strip(),
            "messages": messages,
        }


def extract_turn(thread_response: Mapping[str, Any], turn_id: str) -> dict[str, Any] | None:
    """Extract a normalized turn result from a ``thread/read`` response.

    This is deliberately a transport helper: it reports what the app-server
    persisted and does not decide whether the returned text is valid evidence
    or whether a workflow should advance.
    """
    requested_id = str(turn_id or "").strip()
    thread = thread_response.get("thread") if isinstance(thread_response, Mapping) else None
    if not isinstance(thread, Mapping):
        return None
    turns = thread.get("turns")
    if not isinstance(turns, list):
        return None
    for candidate in turns:
        if not isinstance(candidate, Mapping) or str(candidate.get("id") or "") != requested_id:
            continue
        items = candidate.get("items")
        messages = AgentMessageAccumulator()
        if isinstance(items, list):
            for item in items:
                if isinstance(item, Mapping) and item.get("type") == "agentMessage":
                    messages.complete(item)
        normalized = messages.normalized()
        result: dict[str, Any] = {
            "thread_id": str(thread.get("id") or ""),
            "turn_id": requested_id,
            "status": str(candidate.get("status") or "unknown"),
            "text": normalized["text"],
        }
        if normalized["commentary"]:
            result["commentary"] = normalized["commentary"]
        if normalized["messages"]:
            result["messages"] = normalized["messages"]
        if candidate.get("error") is not None:
            result["error"] = candidate.get("error")
        metrics = turn_metrics(candidate)
        if metrics:
            result["metrics"] = metrics
        result["turn"] = dict(candidate)
        return result
    return None


def is_terminal_turn_status(status: object) -> bool:
    """Return whether an app-server turn status is terminal."""
    return str(status or "").replace("_", "").lower() in {"completed", "interrupted", "failed"}


def make_wait_turn_result(result: Mapping[str, Any], *, wait_status: str, poll_count: int) -> dict[str, Any]:
    normalized = dict(result)
    normalized["wait_status"] = wait_status
    normalized["poll_count"] = poll_count
    return normalized


async def wait_for_turn_terminal(
    client: ProtocolClient,
    thread_id: str,
    turn_id: str,
    *,
    timeout: float | None,
    wait_timeout: float | None,
    poll_interval: float,
) -> tuple[int, dict[str, Any]]:
    """Poll the persisted turn until it is terminal, without resuming it.

    Reading the persisted thread avoids changing subscriptions or the active
    turn binding.  A missing turn is treated as a transient read race until
    the caller's overall wait deadline expires.
    """
    deadline = TurnDeadline(wait_timeout)
    latest: dict[str, Any] = {"thread_id": thread_id, "turn_id": turn_id, "status": "not_found", "text": ""}
    poll_count = 0
    while True:
        try:
            deadline.remaining_timeout(None)
            response = await client.read_thread(thread_id, timeout, include_turns=True, deadline=deadline)
        except asyncio.TimeoutError:
            return EXIT_TIMEOUT, make_wait_turn_result(latest, wait_status="timeout", poll_count=poll_count)
        poll_count += 1
        extracted = extract_turn(response, turn_id)
        if extracted is not None:
            latest = extracted
            if is_terminal_turn_status(extracted.get("status")):
                return EXIT_SUCCESS, make_wait_turn_result(extracted, wait_status="terminal", poll_count=poll_count)
        try:
            await asyncio.sleep(deadline.remaining_timeout(poll_interval))
        except asyncio.TimeoutError:
            return EXIT_TIMEOUT, make_wait_turn_result(latest, wait_status="timeout", poll_count=poll_count)


async def default_notification_handler(ws: Any, message: dict[str, Any], verbosity: int = 0) -> bool:
    method = message.get("method", "")
    params = message.get("params", {})
    if method in {"thread/status/changed", "thread/archived"} and verbosity >= 1:
        thread_id = params.get("threadId", "?")
        if method == "thread/status/changed":
            detail = f"status={json.dumps(params.get('status', {}))}"
        else:
            detail = f"params={json.dumps(params)}"
        print(f"[{method}] thread={thread_id} {detail}", file=sys.stderr)
    return False


def _bounded_json(value: Any, limit: int = 2000) -> str:
    try:
        rendered = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        rendered = repr(value)
    if len(rendered) > limit:
        return rendered[: max(0, limit - 16)] + "... [truncated]"
    return rendered


def approval_request_summary(method: str, params: Mapping[str, Any]) -> str:
    """Render the bounded authorization scope before asking for a decision."""
    lines = [f"\nApproval requested for {method}."]
    displayed = False
    for key in ("command", "cmd", "cwd", "reason", "permissions", "changes", "fileChanges", "patch"):
        if key in params:
            lines.append(f"  {key}: {_bounded_json(params[key])}")
            displayed = True
    if not displayed:
        lines.append(f"  details: {_bounded_json(params)}")
    return "\n".join(lines)


async def _prompt_choice_async(prompt: str, valid: set[str], default: str) -> str:
    # Human input must not stop the transport loop from receiving unrelated
    # messages or completing other protocol work.
    return await asyncio.to_thread(prompt_choice, prompt, valid, default)


async def default_server_request_handler(ws: Any, message: dict[str, Any], _verbosity: int = 0) -> bool:
    if not is_server_request(message):
        return False
    method = message.get("method", "")
    req_id = message.get("id")
    params = message.get("params", {})
    if not isinstance(params, Mapping):
        params = {}
    if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval", "execCommandApproval", "applyPatchApproval"}:
        if _interactive_approvals_enabled:
            print(approval_request_summary(method, params), file=sys.stderr)
            choice = await _prompt_choice_async("Approve? [a]ccept/[d]ecline (default d): ", {"a", "d"}, "d")
            result = {"decision": "accept" if choice == "a" else "decline"}
        else:
            result = {"decision": "decline"}
    elif method == "item/permissions/requestApproval":
        if _interactive_approvals_enabled:
            print(approval_request_summary(method, params), file=sys.stderr)
            choice = await _prompt_choice_async("Grant permissions? [g]rant/[d]eny (default d): ", {"g", "d"}, "d")
            result = {"permissions": params.get("permissions", {}) if choice == "g" else {}, "scope": "turn"}
        else:
            result = {"permissions": {}, "scope": "turn"}
    elif method == "mcpServer/elicitation/request":
        result = {"action": "decline"}
    elif method == "item/tool/requestUserInput":
        # The current v2 server request requires an answers map.  The
        # non-interactive client has no user-input channel, so decline by
        # returning the schema-valid empty answer set.
        result = {"answers": {}}
    elif method == "item/tool/call":
        result = {"success": False, "contentItems": []}
    else:
        await ws.send(json.dumps({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not supported by this client: {method}"}}))
        return True
    await ws.send(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}))
    return True


def insecure_remote_uri_warning(uri: str, headers: Mapping[str, str]) -> str | None:
    """Warn when credentials would cross a network in cleartext.

    Only ``ws://`` to a non-loopback host qualifies: local connections stay on the
    machine, and ``wss://`` is encrypted.  Returns ``None`` when there is nothing to say.
    """
    parsed = urlparse(uri)
    if parsed.scheme != "ws":
        return None
    host = (parsed.hostname or "").lower()
    if host in ("127.0.0.1", "::1", "localhost", ""):
        return None
    detail = "Any headers you send, including bearer tokens, and the full prompt text are readable on the path."
    if any(key.lower() == "authorization" for key in headers):
        detail = "The Authorization header you are sending is exposed in cleartext to anything on the path."
    return f"WARNING: {uri} is an unencrypted connection to a remote host. {detail} Use wss:// or tunnel the connection."


def parse_headers(
    raw_headers: list[str],
    header_env: list[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw in raw_headers:
        if ":" not in raw:
            raise ValueError(f"Malformed header: {raw}")
        name, value = raw.split(":", 1)
        if not name.strip():
            raise ValueError(f"Malformed header: {raw}")
        headers[name.strip()] = value.strip()
    environment = os.environ if environ is None else environ
    for binding in header_env or []:
        if "=" not in binding:
            raise ValueError(f"Malformed header environment binding: {binding}")
        name, variable = binding.split("=", 1)
        name = name.strip()
        variable = variable.strip()
        if not name or not variable:
            raise ValueError(f"Malformed header environment binding: {binding}")
        if variable not in environment:
            raise ValueError(f"Header environment variable is not set: {variable}")
        headers[name] = str(environment[variable])
    return headers


def install_sigint_handler(loop: asyncio.AbstractEventLoop) -> None:
    def _force_exit() -> None:
        loop.call_soon_threadsafe(loop.stop)

    def async_handler() -> None:
        if _cancel.active_turn_id and not _cancel.cancel_requested:
            _cancel.cancel_requested = True
            print("\nCtrl+C: requesting turn cancel... (press again to force exit)", file=sys.stderr)
        else:
            _force_exit()

    try:
        loop.add_signal_handler(signal.SIGINT, async_handler)
        return
    except NotImplementedError:
        pass

    def windows_handler(*_: object) -> None:
        if _cancel.active_turn_id and not _cancel.cancel_requested:
            _cancel.cancel_requested = True
            print("\nCtrl+C: requesting turn cancel... (press again to force exit)", file=sys.stderr)
            loop.call_soon_threadsafe(lambda: None)
        else:
            _force_exit()

    signal.signal(signal.SIGINT, windows_handler)


def make_thread_params(
    args: argparse.Namespace,
    cwd: str | None,
    developer_instructions: str | None,
    *,
    include_sandbox: bool = True,
    include_project: bool = True,
    exclude_turns: bool = False,
    creation: bool = True,
) -> dict[str, Any]:
    if getattr(args, "preserve_existing_task_settings", False):
        if creation:
            raise ValueError("Preserving existing task settings requires resuming a saved task.")
        return {"excludeTurns": True}
    params: dict[str, Any] = {}
    policy = effective_approval_policy(args, creation=creation)
    if policy is not None:
        params["approvalPolicy"] = policy
    reviewer = effective_approvals_reviewer(args, resumed=not creation)
    if reviewer is not None:
        params["approvalsReviewer"] = reviewer
    personality = getattr(args, "personality", None)
    if creation:
        personality = personality if personality is not None else "pragmatic"
        developer_instructions = developer_instructions if developer_instructions is not None else "Answer concisely."
        params["ephemeral"] = args.ephemeral
    if personality is not None:
        params["personality"] = personality
    if developer_instructions is not None:
        params["developerInstructions"] = developer_instructions
    model = getattr(args, "model", "")
    if not model and creation:
        # Only creation needs a client default. Keep args.model as the caller's
        # explicit override so later resume/turn requests retain omission.
        raw_cwd = str(getattr(args, "cwd", "") or "").strip()
        workspace_dir = (
            None
            if os.name == "nt" and raw_cwd.startswith("/")
            else (Path(raw_cwd).resolve() if raw_cwd else Path.cwd().resolve())
        )
        model = resolve_default_model(workspace_dir)
    if model:
        params["model"] = model
    if include_sandbox:
        sandbox = getattr(args, "sandbox", None)
        permissions = str(getattr(args, "permissions", "") or "").strip()
        if bool(sandbox) == bool(permissions):
            raise ValueError(
                "exactly one of --sandbox or --permissions is required when creating a new prompt thread."
            )
        if permissions:
            params["permissions"] = permissions
        else:
            params["sandbox"] = sandbox
    if cwd is not None:
        params["cwd"] = cwd
    project_id = str(getattr(args, "project_id", "") or "").strip()
    if include_project and project_id:
        params["projectId"] = project_id
    workspace_roots = list(getattr(args, "runtime_workspace_root", ()) or ())
    if workspace_roots:
        params["runtimeWorkspaceRoots"] = workspace_roots
    if exclude_turns:
        params["excludeTurns"] = True
    return params


def make_project_create_params(args: argparse.Namespace) -> dict[str, Any]:
    name = str(getattr(args, "create_project", "") or "").strip()
    roots = [normalize_protocol_cwd(value) for value in (getattr(args, "project_root", ()) or ())]
    idempotency_key = str(getattr(args, "project_idempotency_key", "") or "").strip()
    if not name:
        raise ValueError("--create-project requires a non-empty name.")
    if not roots or any(root is None for root in roots):
        raise ValueError("--create-project requires at least one non-empty --project-root.")
    if not idempotency_key:
        raise ValueError("--create-project requires --project-idempotency-key.")
    metadata: dict[str, str] = {}
    for item in getattr(args, "project_metadata", ()) or ():
        key, separator, value = item.partition("=")
        if not separator or not key.strip():
            raise ValueError("--project-metadata must use KEY=VALUE with a non-empty key.")
        metadata[key.strip()] = value
    params: dict[str, Any] = {
        "name": name,
        "roots": [{"path": root} for root in roots],
        "idempotencyKey": idempotency_key,
    }
    if metadata:
        params["metadata"] = metadata
    return params


def make_project_import_params(args: argparse.Namespace) -> dict[str, Any]:
    name = str(getattr(args, "import_project", "") or "").strip()
    roots = [normalize_protocol_cwd(value) for value in (getattr(args, "project_root", ()) or ())]
    threads = [str(value).strip() for value in (getattr(args, "project_thread", ()) or ())]
    idempotency_key = str(getattr(args, "project_idempotency_key", "") or "").strip()
    if not name:
        raise ValueError("--import-project requires a non-empty name.")
    if not roots or any(root is None for root in roots):
        raise ValueError("--import-project requires at least one non-empty --project-root.")
    if not threads or any(not thread for thread in threads):
        raise ValueError("--import-project requires at least one non-empty --project-thread.")
    if not idempotency_key:
        raise ValueError("--import-project requires --project-idempotency-key.")
    metadata: dict[str, str] = {}
    for item in getattr(args, "project_metadata", ()) or ():
        key, separator, value = item.partition("=")
        if not separator or not key.strip():
            raise ValueError("--project-metadata must use KEY=VALUE with a non-empty key.")
        metadata[key.strip()] = value
    params: dict[str, Any] = {
        "name": name,
        "roots": [{"path": root} for root in roots],
        "threads": threads,
        "idempotencyKey": idempotency_key,
    }
    if metadata:
        params["metadata"] = metadata
    return params


def effective_approval_policy(args: argparse.Namespace, *, creation: bool = True) -> str | None:
    """Resolve the wire approval policy for creation and persisted-thread resume."""
    configured = str(getattr(args, "approval_policy", "") or "").strip()
    if configured:
        return configured
    if getattr(args, "repl", False) and getattr(args, "interactive_approvals", False):
        return "on-request"
    return "never" if creation else "on-request"


def effective_approvals_reviewer(args: argparse.Namespace, *, resumed: bool = False) -> str | None:
    """Apply the omitted resume policy's approve-for-me default.

    This deliberately does not claim to preserve a resumed thread's unknown
    server-owned approval configuration; the client does not inspect it.
    """
    if not resumed:
        return None
    if str(getattr(args, "approval_policy", "") or "").strip():
        return None
    if getattr(args, "repl", False) and getattr(args, "interactive_approvals", False):
        return None
    return "auto_review"


def effective_turn_approval_policy(args: argparse.Namespace, *, resumed: bool = False) -> str | None:
    """Resolve turn policy without applying the resume default to fresh turns."""
    configured = str(getattr(args, "approval_policy", "") or "").strip()
    if configured:
        return configured
    if getattr(args, "repl", False) and getattr(args, "interactive_approvals", False):
        return "on-request"
    return "on-request" if resumed else None


def make_json_result(
    thread_id: str,
    turn_id: str,
    text: str,
    status: str,
    error: str | None = None,
    *,
    sandbox: str | None = None,
    metrics: Mapping[str, Any] | None = None,
    commentary: str | None = None,
    messages: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "thread_id": thread_id,
        "turn_id": turn_id,
        "status": status,
        "text": text,
        "sandbox": sandbox,
    }
    if error is not None:
        result["error"] = error
    if commentary:
        result["commentary"] = commentary
    if messages:
        result["messages"] = [dict(message) for message in messages]
    if metrics:
        result["metrics"] = dict(metrics)
    return result


def operation_context(args: argparse.Namespace) -> dict[str, str]:
    return {
        "thread_id": str(getattr(args, "_active_thread_id", "") or ""),
        "turn_id": str(getattr(args, "_active_turn_id", "") or ""),
        "phase": str(getattr(args, "_operation_phase", "unknown") or "unknown"),
    }


def make_failure_result(
    args: argparse.Namespace,
    *,
    kind: str,
    message: str,
    status: str = "unknown",
    phase: str | None = None,
    detail: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    context = operation_context(args)
    result: dict[str, Any] = {
        "status": status,
        "phase": phase or context["phase"],
        "thread_id": context["thread_id"],
        "turn_id": context["turn_id"],
        "sandbox": getattr(args, "effective_sandbox", None),
        "error": {"kind": kind, "message": message},
    }
    if detail:
        result["error"].update(dict(detail))
    return result


def emit_failure(args: argparse.Namespace, message: str, result: Mapping[str, Any]) -> None:
    if getattr(args, "json", False):
        safe_print(json.dumps(dict(result), indent=2))
    else:
        print(message, file=sys.stderr)


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            parsed = float(value)
        except ValueError:
            return None
        return int(parsed) if parsed.is_integer() else parsed
    return None


def _first(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _timestamp_seconds(value: Any) -> float | None:
    numeric = _number(value)
    if numeric is not None:
        # Protocol timestamps are commonly milliseconds; accept seconds too.
        return float(numeric) / 1000 if numeric > 10_000_000_000 else float(numeric)
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def idle_duration_seconds(thread: Mapping[str, Any], now: float | None = None) -> float | None:
    """Return elapsed time since the persisted thread's last update."""
    updated = _timestamp_seconds(_first(thread, "updatedAt", "updated_at", "lastActivityAt"))
    if updated is None:
        return None
    return max(0.0, (datetime.now(timezone.utc).timestamp() if now is None else now) - updated)


def turn_metrics(
    turn: Mapping[str, Any],
    *,
    usage_override: Mapping[str, Any] | None = None,
    latency_ms: int | None = None,
    idle_seconds: float | None = None,
) -> dict[str, Any]:
    """Normalize server turn usage without losing the server's naming choices."""
    metrics: dict[str, Any] = {}
    model = _first(turn, "model", "modelName", "model_id", "modelId")
    if isinstance(model, str) and model:
        metrics["model"] = model
    usage_candidates = [usage_override] if usage_override is not None else []
    usage_candidates += [turn.get(key) for key in ("usage", "tokenUsage", "token_usage", "metrics")]
    usage = next((candidate for candidate in usage_candidates if isinstance(candidate, Mapping)), {})
    nested_usage = _first(usage, "lastTokenUsage", "last_token_usage", "last")
    if isinstance(nested_usage, Mapping):
        usage = nested_usage
    input_details = _first(usage, "input_tokens_details", "inputTokensDetails")
    if isinstance(input_details, Mapping):
        usage = {**usage, **input_details}
    aliases = {
        "input_tokens": ("input_tokens", "inputTokens"),
        "output_tokens": ("output_tokens", "outputTokens"),
        "cached_tokens": ("cached_tokens", "cachedTokens", "cachedInputTokens", "cached_input_tokens", "cache_read_input_tokens"),
        "cache_write_tokens": ("cache_write_tokens", "cacheWriteTokens", "cacheWriteInputTokens", "cache_write_input_tokens", "cacheCreationInputTokens", "cache_creation_input_tokens"),
    }
    for output_name, keys in aliases.items():
        value = _number(_first(usage, *keys))
        if value is not None:
            metrics[output_name] = value
    if latency_ms is not None:
        metrics["latency_ms"] = latency_ms
    if idle_seconds is not None:
        metrics["idle_duration_seconds"] = round(max(0.0, idle_seconds), 3)
    return metrics


def make_turn_params(
    args: argparse.Namespace,
    thread_id: str,
    cwd: str | None,
    prompt: str,
    *,
    resumed: bool = False,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "threadId": thread_id,
        "input": [{"type": "text", "text": prompt}],
    }
    if getattr(args, "output_schema", ""):
        params["outputSchema"] = json.loads(args.output_schema)
    if getattr(args, "preserve_existing_task_settings", False):
        return params
    policy = effective_turn_approval_policy(args, resumed=resumed)
    if policy is not None:
        params["approvalPolicy"] = policy
    reviewer = effective_approvals_reviewer(args, resumed=resumed)
    if reviewer is not None:
        params["approvalsReviewer"] = reviewer
    if getattr(args, "personality", None) is not None:
        params["personality"] = args.personality
    if getattr(args, "model", ""):
        params["model"] = args.model
    effort = str(getattr(args, "effort", "") or "").strip()
    if effort:
        params["effort"] = effort
    if cwd is not None:
        params["cwd"] = cwd
    workspace_roots = list(getattr(args, "runtime_workspace_root", ()) or ())
    if workspace_roots:
        params["runtimeWorkspaceRoots"] = workspace_roots
    permissions = str(getattr(args, "permissions", "") or "").strip()
    if permissions:
        # The v2 protocol explicitly supports selecting a named profile on
        # turn/start. This is required when runtimeWorkspaceRoots are rebound
        # for a persisted thread; the selector is not sent to thread/resume.
        params["permissions"] = permissions
    return params


def make_detach_result(
    thread_id: str,
    turn_id: str,
    turn_status: str,
    unsubscribe_status: str,
    *,
    sandbox: str | None = None,
    metrics: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "thread_id": thread_id,
        "turn_id": turn_id,
        "status": "detached",
        "turn_status": turn_status,
        "unsubscribe_status": unsubscribe_status,
        "sandbox": sandbox,
    }
    if metrics:
        result["metrics"] = dict(metrics)
    return result


def thread_sandbox(thread_response: Mapping[str, Any]) -> str | None:
    thread = thread_response.get("thread", {})
    if not isinstance(thread, Mapping):
        return None
    sandbox = thread.get("sandbox", thread.get("sandboxPolicy"))
    if isinstance(sandbox, Mapping):
        sandbox = sandbox.get("type")
    return sandbox if isinstance(sandbox, str) else None


def sandbox_validation_error(args: argparse.Namespace, inspection_operation: bool) -> str | None:
    """Return a CLI error for permission-policy selection, if prompt dispatch is unsafe."""
    if inspection_operation:
        return None
    sandbox = getattr(args, "sandbox", None)
    permissions = str(getattr(args, "permissions", "") or "").strip()
    if args.thread_id:
        if sandbox:
            return (
                "Cannot use --sandbox when resuming an existing thread. "
                "Use --permissions to select a named turn profile, or start a fresh thread to choose a legacy sandbox."
            )
        return None
    if bool(sandbox) == bool(permissions):
        return "exactly one of --sandbox or --permissions is required when creating a new prompt thread."
    return None


def validate_existing_task_args(args: argparse.Namespace, inspection_operation: bool) -> None:
    expected_cwd = getattr(args, "expect_cwd", None)
    expected_project = getattr(args, "expect_project_id", None)
    if not getattr(args, "preserve_existing_task_settings", False):
        if expected_cwd is not None or expected_project is not None:
            raise ValueError("--expect-cwd and --expect-project-id require --preserve-existing-task-settings.")
        return
    if inspection_operation or not args.thread_id.strip() or args.thread_id != args.thread_id.strip():
        raise ValueError("--preserve-existing-task-settings requires a saved --thread-id for prompt dispatch.")
    if not expected_project or expected_project != expected_project.strip():
        raise ValueError("--preserve-existing-task-settings requires a nonempty --expect-project-id.")
    # Interpret the provider's path lexically, without resolving it on the client host.
    raw_path = expected_cwd or ""
    if raw_path.startswith("/") and not raw_path.startswith("//"):
        path = PurePosixPath(raw_path)
    else:
        raw_path = raw_path.replace("/", "\\")
        path = PureWindowsPath(raw_path)
    if not path.is_absolute() or ".." in path.parts or str(path) != raw_path or "\0" in raw_path:
        raise ValueError("--expect-cwd must be a canonical absolute provider path.")
    conflicts = {
        "--cwd": args.cwd, "--project-id": args.project_id, "--permissions": args.permissions,
        "--sandbox": args.sandbox, "--approval-policy": args.approval_policy,
        "--runtime-workspace-root": args.runtime_workspace_root, "--repl": args.repl,
        "--interactive-approvals": args.interactive_approvals, "--ephemeral": args.ephemeral,
        "--resume-ttl": args.resume_ttl != 0, "--model": args.model, "--effort": args.effort,
        "--personality": args.personality is not None, "--instructions": args.instructions is not None,
    }
    for flag, enabled in conflicts.items():
        if enabled:
            raise ValueError(f"{flag} conflicts with --preserve-existing-task-settings.")


def active_turn_ids(thread_response: Mapping[str, Any]) -> list[str]:
    """Return the IDs of in-progress turns reported by ``thread/read``."""
    thread = thread_response.get("thread", {})
    if not isinstance(thread, Mapping):
        return []
    turns = thread.get("turns", [])
    if not isinstance(turns, list):
        return []
    active: list[str] = []
    for turn in turns:
        if not isinstance(turn, Mapping):
            continue
        status = str(turn.get("status", "")).replace("_", "").lower()
        turn_id = str(turn.get("id", ""))
        if status == "inprogress" and turn_id:
            active.append(turn_id)
    return active


async def wait_for_interrupted_turns(
    client: ProtocolClient,
    thread_id: str,
    turn_ids: list[str],
    timeout: float | None,
) -> None:
    """Wait for cancellation notifications before starting the unload grace period."""
    pending = set(turn_ids)
    while pending:
        message = await client.recv_json(timeout)
        if message.get("method") != "turn/completed":
            continue
        turn = message.get("params", {}).get("turn", {})
        if turn.get("id") == "":
            continue
        if turn.get("id") in pending:
            pending.remove(turn["id"])


async def wait_for_thread_unload(
    client: ProtocolClient,
    thread_id: str,
    grace_period: float,
    message_timeout: float | None,
) -> str:
    """Keep the connection alive through the documented no-subscriber grace period."""
    if grace_period <= 0:
        return "wait_skipped"
    deadline = TurnDeadline(grace_period)
    while True:
        try:
            message = await client.recv_json(deadline.remaining_timeout(message_timeout), deadline)
        except asyncio.TimeoutError:
            if deadline.deadline is not None and monotonic() >= deadline.deadline:
                return "grace_period_elapsed"
            continue
        method = message.get("method")
        params = message.get("params", {})
        if params.get("threadId") != thread_id:
            continue
        if method == "thread/closed":
            return "thread_closed"
        if method == "thread/status/changed" and params.get("status", {}).get("type") == "notLoaded":
            return "thread_closed"


async def run_thread_unload(
    client: ProtocolClient,
    thread_id: str,
    timeout: float | None,
    grace_period: float,
) -> dict[str, Any]:
    """Interrupt, clean, unsubscribe, and wait for one thread's unload window.

    ``thread/unsubscribe`` only affects the current connection. The resume call
    opens the target thread without adding a prompt or overrides; its unsubscribe
    response is authoritative about whether this connection was subscribed. A
    closed notification proves unload; elapsed time does not prove this client
    was the last subscriber.
    """
    await client.resume_thread({"threadId": thread_id}, timeout)
    thread = await client.read_thread(thread_id, timeout, include_turns=True)
    interrupted_turn_ids = active_turn_ids(thread)
    for turn_id in interrupted_turn_ids:
        await client.interrupt_turn(thread_id, turn_id, timeout=timeout)
    if interrupted_turn_ids:
        await wait_for_interrupted_turns(client, thread_id, interrupted_turn_ids, timeout)
    clean_result = await client.clean_background_terminals(thread_id, timeout)
    unsubscribe_result = await client.unsubscribe_thread(thread_id, timeout)
    unsubscribe_status = str(unsubscribe_result.get("status", "unknown"))
    unload_status = "not_waited"
    if unsubscribe_status == "unsubscribed":
        unload_status = await wait_for_thread_unload(client, thread_id, grace_period, timeout)
    return {
        "thread_id": thread_id,
        "status": "unload_requested",
        "interrupted_turn_ids": interrupted_turn_ids,
        "background_terminals_cleaned": clean_result,
        "unsubscribe_status": unsubscribe_status,
        "unload_status": unload_status,
        "unload_grace_period_seconds": grace_period,
    }


async def ensure_thread(
    client: ProtocolClient,
    args: argparse.Namespace,
    cwd: str | None,
    timeout: float | None,
    resume_timeout: float | None,
    *,
    force_new: bool = False,
) -> tuple[str, bool]:
    preserve_settings = getattr(args, "preserve_existing_task_settings", False)
    rotation_reason = "forced_new_thread" if force_new else "resume_ttl_exceeded"
    if args.thread_id and not force_new:
        resume_ttl = float(getattr(args, "resume_ttl", 0) or 0)
        if resume_ttl > 0 and hasattr(client, "read_thread"):
            inspected = await client.read_thread(args.thread_id, resume_timeout, include_turns=False)
            candidate = inspected.get("thread")
            if isinstance(candidate, Mapping):
                idle = idle_duration_seconds(candidate)
                if idle is not None:
                    args.resume_idle_duration_seconds = idle
                    if idle > resume_ttl:
                        force_new = True
                else:
                    force_new = True
                    rotation_reason = "resume_ttl_unavailable"
            else:
                force_new = True
                rotation_reason = "resume_ttl_unavailable"
        elif resume_ttl > 0:
            force_new = True
            rotation_reason = "resume_ttl_unavailable"
        if force_new:
            try:
                start_params = make_thread_params(args, cwd, args.instructions)
            except ValueError as exc:
                raise ValueError(
                    "A fresh thread is required for this rotation, but no creation permission selector is available. "
                    "Pass --permissions PROFILE_ID (or start without --thread-id and choose --sandbox)."
                ) from exc
            result = await client.start_thread(start_params, timeout)
            thread_id = result["thread"]["id"]
            args.effective_sandbox = str(getattr(args, "permissions", "") or "").strip() or args.sandbox
            args._resumed = False
            args.rotation = {"decision": "fresh_thread", "reason": rotation_reason}
            if args.print_thread_id:
                print(f"THREAD_ID={thread_id}", file=sys.stderr)
            return thread_id, False
        params = make_thread_params(
            args,
            cwd,
            args.instructions,
            include_sandbox=False,
            include_project=False,
            exclude_turns=True,
            creation=False,
        )
        params["threadId"] = args.thread_id
        if preserve_settings:
            result = await client.request("thread/resume", params, timeout=resume_timeout, retry_overload=False)
            thread = result.get("thread") if isinstance(result, Mapping) else None
            if (
                not isinstance(thread, Mapping)
                or thread.get("id") != args.thread_id
                or thread.get("projectId") != args.expect_project_id
                or thread.get("cwd") != args.expect_cwd
                or result.get("cwd", args.expect_cwd) != args.expect_cwd
                or thread.get("ephemeral", False) is not False
            ):
                raise ValueError("The resumed task does not match the expected task, project, and working directory.")
        else:
            result = await client.resume_thread(params, resume_timeout)
        status = result.get("thread", {}).get("status", {})
        status_type = status.get("type") if isinstance(status, dict) else status
        if status_type in {"systemError", "notLoaded"}:
            raise RpcError(-32000, f"thread/resume returned unusable status: {status_type}", method="thread/resume")
        args.effective_sandbox = thread_sandbox(result)
        args._resumed = True
        args.rotation = {"decision": "resume", "reason": "within_resume_ttl"} if resume_ttl > 0 else {"decision": "resume"}
        resumed_thread = result.get("thread")
        if isinstance(resumed_thread, Mapping) and not hasattr(args, "resume_idle_duration_seconds"):
            idle = idle_duration_seconds(resumed_thread)
            if idle is not None:
                args.resume_idle_duration_seconds = idle
        return args.thread_id, True
    result = await client.start_thread(make_thread_params(args, cwd, args.instructions), timeout)
    thread_id = result["thread"]["id"]
    args.effective_sandbox = str(getattr(args, "permissions", "") or "").strip() or args.sandbox
    args._resumed = False
    if args.print_thread_id:
        print(f"THREAD_ID={thread_id}", file=sys.stderr)
    return thread_id, False


async def run_turn(
    client: ProtocolClient,
    args: argparse.Namespace,
    thread_id: str,
    cwd: str | None,
    prompt: str,
    timeout: float | None,
    deadline_seconds: float | None,
) -> tuple[int, dict[str, Any] | None]:
    deadline = TurnDeadline(deadline_seconds)
    started_at = monotonic()
    turn_id = ""
    usage: Mapping[str, Any] | None = None
    actual_model: str | None = None
    args._active_thread_id = thread_id
    args._active_turn_id = ""
    args._operation_phase = "starting_turn"
    turn_idle_seconds = getattr(args, "resume_idle_duration_seconds", None)
    previous_completed = getattr(args, "_last_turn_completed_at", None)
    if isinstance(previous_completed, (int, float)):
        turn_idle_seconds = max(0.0, started_at - previous_completed)

    try:
        request_options = {"retry_overload": False} if getattr(args, "preserve_existing_task_settings", False) else {}
        turn = await client.request(
            "turn/start",
            make_turn_params(args, thread_id, cwd, prompt, resumed=bool(getattr(args, "_resumed", False))),
            timeout=timeout,
            deadline=deadline,
            **request_options,
        )
        turn_id = turn["turn"]["id"]
        args._active_turn_id = turn_id
        args._operation_phase = "waiting_for_completion"
        started_turn = turn.get("turn", {})
        if isinstance(started_turn, Mapping):
            model = _first(started_turn, "model", "modelName", "model_id", "modelId")
            if isinstance(model, str) and model:
                actual_model = model
        _cancel.active_turn_id = turn_id
        _cancel.cancel_requested = False
        messages = AgentMessageAccumulator()
        while True:
            # Ctrl+C only flips the cancel flag; the interrupt RPC is sent on the next loop
            # iteration, so a quiet/stalled recv still waits for a timeout or a server message.
            if _cancel.cancel_requested and _cancel.active_turn_id == turn_id:
                try:
                    await client.interrupt_turn(thread_id, turn_id, timeout=timeout)
                except Exception:
                    pass
                print("\nInterrupting turn...", file=sys.stderr)
                _cancel.cancel_requested = False
            message = await client.recv_json(timeout, deadline)
            method = message.get("method")
            params = message.get("params", {})
            if method == "thread/tokenUsage/updated" and params.get("threadId") in {None, thread_id}:
                candidate = _first(params, "lastTokenUsage", "last_token_usage", "tokenUsage", "token_usage", "usage")
                if isinstance(candidate, Mapping):
                    usage = candidate
            elif method == "rawResponse/completed" and params.get("turnId") == turn_id:
                candidate = params.get("usage")
                if isinstance(candidate, Mapping):
                    usage = candidate
            elif method == "model/rerouted" and params.get("turnId") == turn_id:
                model = params.get("toModel")
                if isinstance(model, str) and model:
                    actual_model = model
            elif method == "model/safetyBuffering/updated" and params.get("turnId") == turn_id:
                model = params.get("model")
                if isinstance(model, str) and model:
                    actual_model = model
            elif method == "turn/started" and params.get("turn", {}).get("id") == turn_id:
                started_event_turn = params.get("turn", {})
                model = _first(started_event_turn, "model", "modelName", "model_id", "modelId")
                if isinstance(model, str) and model:
                    actual_model = model
            if method == "item/agentMessage/delta" and params.get("turnId") == turn_id:
                delta = params.get("delta", "")
                messages.add_delta(
                    delta,
                    item_id=_message_item_id(params),
                    phase=_message_phase(params),
                )
                if not args.no_stream and not args.json:
                    safe_print(delta, end="", flush=True)
            elif method == "item/completed" and params.get("turnId") == turn_id:
                item = params.get("item", {})
                if isinstance(item, Mapping) and item.get("type") == "agentMessage":
                    messages.complete(
                        item,
                        item_id=_message_item_id(params, item),
                        phase=_message_phase(item) or _message_phase(params),
                    )
            elif method == "turn/completed" and params.get("turn", {}).get("id") == turn_id:
                completed_turn = params.get("turn", {})
                status = completed_turn.get("status", "completed")
                if isinstance(completed_turn, Mapping):
                    model = _first(completed_turn, "model", "modelName", "model_id", "modelId")
                    if isinstance(model, str) and model:
                        actual_model = model
                    direct_usage = _first(completed_turn, "usage", "tokenUsage", "token_usage")
                    if isinstance(direct_usage, Mapping):
                        usage = direct_usage
                normalized_messages = messages.normalized()
                text = normalized_messages["text"]
                enriched_turn = dict(completed_turn) if isinstance(completed_turn, Mapping) else {}
                if actual_model:
                    enriched_turn["model"] = actual_model
                metrics = turn_metrics(
                    enriched_turn,
                    usage_override=usage,
                    latency_ms=int(round((monotonic() - started_at) * 1000)),
                    idle_seconds=turn_idle_seconds,
                )
                rotation = getattr(args, "rotation", None)
                if isinstance(rotation, Mapping):
                    metrics["thread_decision"] = rotation.get("decision")
                if status == "failed":
                    result = make_json_result(
                        thread_id,
                        turn_id,
                        "",
                        "failed",
                        params.get("turn", {}).get("error", "Unknown turn failure"),
                        sandbox=getattr(args, "effective_sandbox", None),
                        metrics=metrics,
                    )
                    _cancel.reset()
                    args._active_turn_id = ""
                    args._operation_phase = "idle"
                    return EXIT_TURN_FAILURE, result if args.json else result
                if args.summary:
                    elapsed_ms = int(round((monotonic() - started_at) * 1000))
                    summary_parts = [f"latency end2end={elapsed_ms}ms"]
                    for key in ("model", "input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens", "idle_duration_seconds"):
                        if key in metrics:
                            summary_parts.append(f"{key}={metrics[key]}")
                    print(f"[summary] {' '.join(summary_parts)}", file=sys.stderr)
                if args.out:
                    Path(args.out).write_text(text, encoding="utf-8")
                if args.json:
                    _cancel.reset()
                    args._active_turn_id = ""
                    args._operation_phase = "idle"
                    return EXIT_SUCCESS, make_json_result(
                        thread_id,
                        turn_id,
                        text,
                        status,
                        sandbox=getattr(args, "effective_sandbox", None),
                        metrics=metrics,
                        commentary=normalized_messages["commentary"],
                        messages=normalized_messages["messages"],
                    )
                if args.no_stream:
                    safe_print(text)
                elif text:
                    safe_print()
                _cancel.reset()
                args._active_turn_id = ""
                args._operation_phase = "idle"
                args._last_turn_completed_at = monotonic()
                return EXIT_SUCCESS, None
            elif method == "turn/failed":
                result = make_json_result(
                    thread_id,
                    turn_id,
                    "",
                    "failed",
                    params.get("error", "Unknown turn failure"),
                    sandbox=getattr(args, "effective_sandbox", None),
                    metrics=turn_metrics(
                        {"model": actual_model} if actual_model else {},
                        usage_override=usage,
                        latency_ms=int(round((monotonic() - started_at) * 1000)),
                        idle_seconds=turn_idle_seconds,
                    ),
                )
                _cancel.reset()
                args._active_turn_id = ""
                args._operation_phase = "idle"
                return EXIT_TURN_FAILURE, result if args.json else result
    except asyncio.CancelledError:
        if turn_id:
            try:
                await client.interrupt_turn(thread_id, turn_id, timeout=timeout)
            except Exception:
                pass
        _cancel.reset()
        return EXIT_SIGINT, None


async def run_detached_turn(
    client: ProtocolClient,
    args: argparse.Namespace,
    thread_id: str,
    cwd: str | None,
    prompt: str,
    timeout: float | None,
) -> dict[str, Any]:
    async def _close_client() -> None:
        close = getattr(client, "close", None)
        if close is None:
            return
        result = close()
        if inspect.isawaitable(result):
            await result

    args._active_thread_id = thread_id
    args._active_turn_id = ""
    args._operation_phase = "starting_turn"
    request_options = {"retry_overload": False} if getattr(args, "preserve_existing_task_settings", False) else {}
    turn = await client.request(
        "turn/start",
        make_turn_params(args, thread_id, cwd, prompt, resumed=bool(getattr(args, "_resumed", False))),
        timeout=timeout,
        **request_options,
    )
    turn_data = turn["turn"]
    turn_id = turn_data["id"]
    args._active_turn_id = turn_id
    args._operation_phase = "unsubscribing"
    turn_status = turn_data.get("status", "unknown")
    metrics = turn_metrics(turn_data)
    rotation = getattr(args, "rotation", None)
    if isinstance(rotation, Mapping):
        metrics["thread_decision"] = rotation.get("decision")
    unsubscribe = await client.unsubscribe_thread(thread_id, timeout=timeout)
    unsubscribe_status = str(unsubscribe.get("status", "unknown"))
    args._operation_phase = "closing_connection"
    await _close_client()
    args._active_turn_id = ""
    args._operation_phase = "idle"
    return make_detach_result(
        thread_id,
        turn_id,
        str(turn_status),
        unsubscribe_status,
        sandbox=getattr(args, "effective_sandbox", None),
        metrics=metrics,
    )


async def run_repl(
    client: ProtocolClient,
    args: argparse.Namespace,
    thread_id: str,
    cwd: str | None,
    timeout: float | None,
    resume_timeout: float | None,
    turn_deadline_seconds: float | None,
) -> int:
    current_timeout = resume_timeout if args.thread_id else timeout
    print("REPL mode. Type /exit to quit, /thread to print thread ID, /new to start a new thread.", file=sys.stderr)
    print(f"THREAD_ID={thread_id}", file=sys.stderr)
    while True:
        try:
            prompt = input("> ").strip()
        except EOFError:
            print(file=sys.stderr)
            return EXIT_SUCCESS
        except KeyboardInterrupt:
            print("\nInterrupted.", file=sys.stderr)
            return EXIT_SIGINT
        if not prompt:
            continue
        prompt = prompt.lstrip(BOM).strip()
        if not prompt:
            continue
        if prompt in {"/exit", "/quit"}:
            return EXIT_SUCCESS
        if prompt == "/thread":
            print(f"THREAD_ID={thread_id}", file=sys.stderr)
            continue
        if prompt == "/new":
            thread_id, _ = await ensure_thread(client, args, cwd, timeout, resume_timeout, force_new=True)
            current_timeout = timeout
            print(f"New thread created. THREAD_ID={thread_id}", file=sys.stderr)
            continue
        exit_code, json_result = await run_turn(client, args, thread_id, cwd, prompt, current_timeout, turn_deadline_seconds)
        if json_result is not None and args.json:
            safe_print(json.dumps(json_result, indent=2))
        if exit_code != EXIT_SUCCESS:
            print("Turn failed. REPL session is still active.", file=sys.stderr)


def resolve_prompt(args: argparse.Namespace) -> str:
    if args.prompt_file:
        if args.prompt_file == "-":
            return sys.stdin.read()
        try:
            return Path(args.prompt_file).read_text(encoding="utf-8")
        except PermissionError as exc:
            raise RuntimeError(f"Cannot read prompt file: {exc}") from exc
        except (UnicodeDecodeError, ValueError) as exc:
            raise ProtocolParseError(f"Prompt file is not valid UTF-8: {exc}") from exc
    return args.prompt or ""


def websocket_close_message(exc: ConnectionClosed, max_size: int) -> str:
    """Explain size-limit closures without confusing local and peer limits."""
    if exc.sent is not None and exc.sent.code == 1009 and not exc.rcvd_then_sent:
        return (
            f"Incoming App Server WebSocket message exceeded the client's {max_size}-byte "
            "limit (close code 1009). For thread history, omit --include-turns or use "
            "--thread-turns THREAD_ID --turns-limit 1 to request a smaller page. "
            f"Details: {exc}"
        )
    if exc.rcvd is not None and exc.rcvd.code == 1009:
        return (
            "App Server rejected an outgoing WebSocket message as too large "
            f"(close code 1009; server-side limit). Details: {exc}"
        )
    return f"WebSocket connection lost: {exc}"


async def run_client(args: argparse.Namespace) -> int:
    global _interactive_approvals_enabled
    args._active_thread_id = str(getattr(args, "thread_id", "") or "")
    args._active_turn_id = ""
    args._operation_phase = "validating"
    raw_cwd = str(getattr(args, "cwd", "") or "").strip()
    timeout = args.timeout if args.timeout > 0 else None
    connect_timeout = args.connect_timeout if args.connect_timeout > 0 else None
    resume_timeout = args.resume_timeout if args.resume_timeout > 0 else None
    turn_deadline = args.turn_deadline if args.turn_deadline > 0 else None
    cwd = normalize_protocol_cwd(raw_cwd)
    _interactive_approvals_enabled = bool(getattr(args, "interactive_approvals", False) and getattr(args, "repl", False))
    try:
        headers = parse_headers(args.header or [], args.header_env or [])
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_BAD_ARGS
    try:
        if args.output_schema:
            json.loads(args.output_schema)
    except json.JSONDecodeError as exc:
        print(f"Invalid --output-schema JSON: {exc}", file=sys.stderr)
        return EXIT_PARSE_ERROR
    try:
        prompt = resolve_prompt(args)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_BAD_ARGS
    except ProtocolParseError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_PARSE_ERROR
    if args.prompt_file and args.prompt:
        print("Cannot use both prompt and --prompt-file.", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.detach and args.repl:
        print("Cannot use --detach with --repl.", file=sys.stderr)
        return EXIT_BAD_ARGS
    inspection_operation = any(
        (
            args.create_project,
            args.import_project,
            args.list_threads,
            args.search_threads,
            args.list_loaded_threads,
            args.read_thread,
            args.read_turn,
            args.thread_turns,
            args.thread_items,
            args.archive_thread,
            args.unarchive_thread,
            args.delete_thread,
            args.background_terminals,
            args.clean_background_terminals,
            args.terminate_background_terminal,
            args.unsubscribe_thread,
            args.interrupt_turn,
            args.steer_turn,
            args.wait_turn,
            args.unload_thread,
            args.set_thread_name,
        )
    )
    try:
        validate_existing_task_args(args, inspection_operation)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.detach and inspection_operation:
        print("Cannot use --detach with inspection or thread-management commands.", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.project_id and args.thread_id:
        print("Cannot use --project-id when resuming with --thread-id.", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.create_project and args.import_project:
        print("Cannot combine --create-project with --import-project.", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.project_thread and not args.import_project:
        print("--project-thread requires --import-project.", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.create_project:
        try:
            make_project_create_params(args)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return EXIT_BAD_ARGS
    elif args.import_project:
        try:
            make_project_import_params(args)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return EXIT_BAD_ARGS
    elif args.project_root or args.project_thread or args.project_idempotency_key or args.project_metadata:
        print("Project roots, threads, idempotency keys and metadata require --create-project or --import-project.", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.thread_id and args.ephemeral:
        print("Cannot use --ephemeral with --thread-id; ephemeral is a creation-only setting.", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.detach and args.ephemeral:
        print("Cannot use --detach with --ephemeral because detached work must be persisted for later reads.", file=sys.stderr)
        return EXIT_BAD_ARGS
    sandbox_error = sandbox_validation_error(args, inspection_operation)
    if sandbox_error:
        print(sandbox_error, file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.unload_grace_period < 0:
        print("--unload-grace-period must be zero or greater.", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.resume_ttl < 0:
        print("--resume-ttl must be zero or greater.", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.wait_turn_timeout < 0:
        print("--wait-turn-timeout must be zero or greater.", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.wait_turn_poll_interval <= 0:
        print("--wait-turn-poll-interval must be greater than zero.", file=sys.stderr)
        return EXIT_BAD_ARGS
    if not args.repl and not inspection_operation and not prompt.strip():
        print("A prompt is required unless --repl or an inspection/thread-management command is used.", file=sys.stderr)
        return EXIT_BAD_ARGS

    connect_kwargs: dict[str, Any] = {"max_size": 8_000_000}
    if headers:
        connect_kwargs["additional_headers"] = headers
    insecure_warning = insecure_remote_uri_warning(args.uri, headers)
    if insecure_warning:
        # stderr only, so --json stdout stays machine-parseable.
        print(insecure_warning, file=sys.stderr)
    if args.ndjson_file:
        open_ndjson(args.ndjson_file)
    loop = asyncio.get_running_loop()
    install_sigint_handler(loop)
    args._operation_phase = "connecting"
    try:
        async with asyncio.timeout(connect_timeout) if connect_timeout else asyncio.timeout(None):
            ws = await websockets.connect(args.uri, **connect_kwargs)
    except asyncio.TimeoutError:
        result = make_failure_result(
            args,
            kind="timeout",
            message=f"Connection timed out after {connect_timeout}s.",
            phase="connecting",
        )
        emit_failure(args, f"Connection timed out after {connect_timeout}s: {args.uri}", result)
        return EXIT_TIMEOUT
    except Exception as exc:
        result = make_failure_result(args, kind="connection_failed", message="App Server connection failed.", phase="connecting")
        emit_failure(args, f"Connection failed: {exc}", result)
        return EXIT_CONNECTION_FAILURE

    try:
        async with ws:
            client = ProtocolClient(ws, handle_server_request=default_server_request_handler, handle_notification=default_notification_handler, verbosity=args.verbose)
            args._operation_phase = "initializing"
            await client.initialize(timeout)
            if args.create_project:
                result = await client.create_project(make_project_create_params(args), timeout)
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.import_project:
                result = await client.import_project(make_project_import_params(args), timeout)
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.list_threads or args.search_threads:
                operation = client.search_threads if args.search_threads else client.list_threads
                result = await operation(
                    timeout,
                    cursor=args.threads_cursor,
                    limit=args.threads_limit,
                    sort_key=args.threads_sort_key,
                    sort_direction=args.threads_sort_direction,
                    cwd=args.filter_cwd,
                    title=args.search_threads or args.filter_title,
                    model_providers=args.model_provider,
                    source_kinds=args.source_kind,
                    archived=args.archived,
                    use_state_db_only=True if args.use_state_db_only else None,
                    parent_thread_id=args.parent_thread_id,
                    ancestor_thread_id=args.ancestor_thread_id,
                    updated_after=args.updated_after,
                    updated_before=args.updated_before,
                )
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.list_loaded_threads:
                result = await client.list_loaded_threads(timeout)
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.read_thread:
                result = await client.read_thread(args.read_thread, timeout, include_turns=args.include_turns)
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.read_turn:
                thread_id, turn_id = args.read_turn
                result = await client.read_thread(thread_id, timeout, include_turns=True)
                extracted = extract_turn(result, turn_id)
                if extracted is None:
                    extracted = {
                        "thread_id": thread_id,
                        "turn_id": turn_id,
                        "status": "not_found",
                        "text": "",
                    }
                safe_print(json.dumps(extracted, indent=2))
                return EXIT_SUCCESS
            if args.thread_turns:
                result = await client.list_thread_turns(
                    args.thread_turns,
                    timeout,
                    cursor=args.turns_cursor,
                    limit=args.turns_limit,
                    sort_direction=args.turns_sort_direction,
                    items_view=args.turns_items_view,
                )
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.thread_items:
                result = await client.list_thread_items(
                    args.thread_items,
                    timeout,
                    cursor=args.items_cursor,
                    limit=args.items_limit,
                    turn_id=args.items_turn_id,
                )
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.archive_thread:
                result = await client.archive_thread(args.archive_thread, timeout)
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.unarchive_thread:
                result = await client.unarchive_thread(args.unarchive_thread, timeout)
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.delete_thread:
                result = await client.delete_thread(args.delete_thread, timeout)
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.background_terminals:
                result = await client.list_background_terminals(
                    args.background_terminals,
                    timeout,
                    cursor=args.background_cursor,
                    limit=args.background_limit,
                )
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.clean_background_terminals:
                result = await client.clean_background_terminals(args.clean_background_terminals, timeout)
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.terminate_background_terminal:
                thread_id, process_id = args.terminate_background_terminal
                result = await client.terminate_background_terminal(thread_id, process_id, timeout)
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.unsubscribe_thread:
                result = await client.unsubscribe_thread(args.unsubscribe_thread, timeout)
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.interrupt_turn:
                thread_id, turn_id = args.interrupt_turn
                result = await client.interrupt_turn(thread_id, turn_id, timeout=timeout)
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.steer_turn:
                thread_id, turn_id, prompt = args.steer_turn
                result = await client.steer_turn(thread_id, turn_id, prompt, timeout=timeout)
                safe_print(
                    json.dumps(
                        {
                            "thread_id": thread_id,
                            "turn_id": turn_id,
                            "status": "steered",
                            "steered_turn_id": str(result.get("turnId") or turn_id),
                        },
                        indent=2,
                    )
                )
                return EXIT_SUCCESS
            if args.wait_turn:
                thread_id, turn_id = args.wait_turn
                code, result = await wait_for_turn_terminal(
                    client,
                    thread_id,
                    turn_id,
                    timeout=timeout,
                    wait_timeout=args.wait_turn_timeout if args.wait_turn_timeout > 0 else None,
                    poll_interval=args.wait_turn_poll_interval,
                )
                safe_print(json.dumps(result, indent=2))
                return code
            if args.unload_thread:
                result = await run_thread_unload(client, args.unload_thread, timeout, args.unload_grace_period)
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            if args.set_thread_name:
                thread_id, name = args.set_thread_name
                result = await client.set_thread_name(thread_id, name, timeout)
                safe_print(json.dumps(result, indent=2))
                return EXIT_SUCCESS
            args._operation_phase = "resolving_thread"
            thread_id, reused = await ensure_thread(client, args, cwd, timeout, resume_timeout)
            args._active_thread_id = thread_id
            args._operation_phase = "idle"
            if args.repl:
                return await run_repl(client, args, thread_id, cwd, timeout, resume_timeout, turn_deadline)
            if args.detach:
                result = await run_detached_turn(client, args, thread_id, cwd, prompt, resume_timeout if reused else timeout)
                if args.json:
                    safe_print(json.dumps(result, indent=2))
                else:
                    safe_print(f"THREAD_ID={result['thread_id']}")
                    safe_print(f"TURN_ID={result['turn_id']}")
                    safe_print(f"TURN_STATUS={result['turn_status']}")
                    safe_print(f"UNSUBSCRIBE_STATUS={result['unsubscribe_status']}")
                    safe_print(f"SANDBOX={result['sandbox'] or 'unknown'}")
                return EXIT_SUCCESS
            code, json_result = await run_turn(client, args, thread_id, cwd, prompt, resume_timeout if reused else timeout, turn_deadline)
            if json_result is not None:
                safe_print(json.dumps(json_result, indent=2))
            return code
    except asyncio.TimeoutError:
        result = make_failure_result(
            args,
            kind="timeout",
            message="Completion or server response was not observed before the deadline.",
        )
        emit_failure(args, "Timed out waiting for server response.", result)
        return EXIT_TIMEOUT
    except ProtocolTransportError as exc:
        result = make_failure_result(args, kind="transport_closed", message=str(exc))
        emit_failure(args, str(exc), result)
        return EXIT_CONNECTION_FAILURE
    except ProtocolParseError as exc:
        result = make_failure_result(args, kind="protocol_parse_error", message=str(exc))
        emit_failure(args, str(exc), result)
        return EXIT_PARSE_ERROR
    except RpcError as exc:
        result = make_failure_result(
            args,
            kind="rpc_error",
            message=exc.message,
            status="error",
            detail=exc.to_dict(),
        )
        if args.json:
            safe_print(json.dumps(result, indent=2))
        else:
            print(f"RPC error [{exc.error_code}]: {exc.message}", file=sys.stderr)
        return EXIT_TURN_FAILURE
    except ValueError as exc:
        result = make_failure_result(args, kind="invalid_arguments", message=str(exc), status="error")
        emit_failure(args, str(exc), result)
        return EXIT_BAD_ARGS
    except RuntimeError as exc:
        if "Local stdout encoding failed" in str(exc):
            print(str(exc), file=sys.stderr)
            return EXIT_TURN_FAILURE
        raise
    except ConnectionClosed as exc:
        message = websocket_close_message(exc, connect_kwargs["max_size"])
        result = make_failure_result(args, kind="transport_closed", message=message)
        emit_failure(args, message, result)
        return EXIT_CONNECTION_FAILURE
    finally:
        if args.ndjson_file:
            close_ndjson()


def main() -> int:
    try:
        return asyncio.run(run_client(parse_args()))
    except KeyboardInterrupt:
        return EXIT_SIGINT
    except RuntimeError as exc:
        if str(exc).startswith("Event loop stopped before Future completed."):
            return EXIT_SIGINT
        raise


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Codex app-server WebSocket client.")
    parser.add_argument("prompt", nargs="?", default="")
    parser.add_argument("--uri", default=DEFAULT_URI)
    parser.add_argument("--cwd", default="", help="Explicit working directory to send; omitted lets app-server choose its default.")
    parser.add_argument("--model", default="", help="Explicit model override. Omitted preserves a resumed thread; new threads use project/user config or the client default.")
    parser.add_argument(
        "--effort",
        choices=("none", "minimal", "low", "medium", "high", "xhigh", "ultra"),
        default="",
        help="Explicit reasoning effort override; omitted preserves the thread's selection (server/model default for new threads).",
    )
    parser.add_argument(
        "--sandbox",
        choices=SANDBOX_CHOICES,
        default=None,
        help="Legacy sandbox policy for a new prompt thread; cannot be combined with --permissions.",
    )
    parser.add_argument(
        "--permissions",
        default="",
        help="Named permission-profile id for a new prompt thread; cannot be combined with --sandbox.",
    )
    parser.add_argument(
        "--runtime-workspace-root",
        action="append",
        default=[],
        help="Absolute writable workspace root to bind through runtimeWorkspaceRoots; may be repeated.",
    )
    parser.add_argument("--personality", default=None, help="Explicit personality override; new threads default to pragmatic, resume preserves omission.")
    parser.add_argument("--instructions", default=None, help="Explicit developer instructions for thread start/resume; new threads default to 'Answer concisely.', resume preserves omission.")
    parser.add_argument("--ephemeral", action="store_true")
    parser.add_argument("--thread-id", default="")
    parser.add_argument(
        "--preserve-existing-task-settings", action="store_true",
        help="Resume a saved --thread-id without settings overrides. Requires --expect-cwd and --expect-project-id.",
    )
    parser.add_argument("--expect-cwd", help="Assert the saved task's canonical absolute provider working directory.")
    parser.add_argument("--expect-project-id", help="Assert the saved task's App Server project ID.")
    parser.add_argument(
        "--project-id",
        default="",
        help="Experimental existing project id to bind on a new thread/start request.",
    )
    parser.add_argument(
        "--create-project",
        default="",
        metavar="NAME",
        help="Experimental: call project/create and print the server response.",
    )
    parser.add_argument(
        "--import-project",
        default="",
        metavar="NAME",
        help="Experimental: call project/import and atomically attach existing threads.",
    )
    parser.add_argument(
        "--project-root",
        action="append",
        default=[],
        metavar="PATH",
        help="Absolute project root for --create-project or --import-project; may be repeated.",
    )
    parser.add_argument(
        "--project-thread",
        action="append",
        default=[],
        metavar="THREAD_ID",
        help="Existing thread to attach with --import-project; may be repeated.",
    )
    parser.add_argument(
        "--project-idempotency-key",
        default="",
        metavar="KEY",
        help="Opaque stable idempotency key required by --create-project or --import-project.",
    )
    parser.add_argument(
        "--project-metadata",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Opaque project metadata for --create-project or --import-project; may be repeated.",
    )
    parser.add_argument("--print-thread-id", action="store_true")
    parser.add_argument("--prompt-file", default="")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-stream", action="store_true")
    parser.add_argument("--repl", action="store_true")
    parser.add_argument("--detach", action="store_true", help="Start a turn, unsubscribe from the thread, print IDs, and exit without waiting for completion.")
    parser.add_argument("--interactive-approvals", action="store_true")
    parser.add_argument(
        "--approval-policy",
        choices=APPROVAL_POLICY_CHOICES,
        default="",
        help=(
            "Explicit app-server approval policy. Interactive REPL selects on-request; "
            "otherwise new threads default to never and ordinary resumes default to "
            "on-request with auto_review when omitted. "
            "Noninteractive approval requests are still declined."
        ),
    )
    parser.add_argument("--output-schema", default="")
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--ndjson-file", default="")
    parser.add_argument("--out", default="")
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--connect-timeout", type=float, default=10)
    parser.add_argument("--resume-timeout", type=float, default=300)
    parser.add_argument(
        "--resume-ttl",
        type=float,
        default=0,
        metavar="SECONDS",
        help="For --thread-id, start a fresh thread when persisted idle time exceeds this TTL; 0 preserves unconditional resume.",
    )
    parser.add_argument("--turn-deadline", type=float, default=0, help="Overall turn deadline in seconds. 0 disables it.")
    parser.add_argument("--header", action="append", default=[])
    parser.add_argument(
        "--header-env",
        action="append",
        default=[],
        metavar="HEADER=ENV_VAR",
        help="Read a header value from an environment variable so credentials do not enter argv.",
    )
    parser.add_argument("-v", "--verbose", action="count", default=0)
    parser.add_argument("--list-threads", action="store_true", help="Call thread/list and print JSON.")
    parser.add_argument("--search-threads", metavar="NAME", help="Search all ordinary and section-scoped pages by name, deduplicated by task ID.")
    parser.add_argument("--list-loaded-threads", action="store_true", help="Call thread/loaded/list and print runtime-loaded thread IDs.")
    parser.add_argument("--read-thread", default="", metavar="THREAD_ID", help="Call thread/read and print JSON.")
    parser.add_argument(
        "--read-turn",
        nargs=2,
        default=None,
        metavar=("THREAD_ID", "TURN_ID"),
        help="Read one persisted turn and print normalized JSON (thread id and turn id required).",
    )
    parser.add_argument(
        "--thread-turns",
        default="",
        metavar="THREAD_ID",
        help="Experimental: call thread/turns/list and print paginated turn history without resuming the thread.",
    )
    parser.add_argument("--turns-cursor", default="", metavar="CURSOR", help="Pagination cursor for --thread-turns.")
    parser.add_argument("--turns-limit", type=int, default=50, metavar="N", help="Page size for --thread-turns (default 50).")
    parser.add_argument("--turns-sort-direction", choices=("asc", "desc"), default="desc", help="Sort direction for --thread-turns.")
    parser.add_argument("--turns-items-view", choices=("notLoaded", "summary", "full"), default="summary", help="Item detail for --thread-turns.")
    parser.add_argument("--thread-items", default="", metavar="THREAD_ID", help="Call thread/items/list and print paginated persisted items.")
    parser.add_argument("--items-turn-id", default="", metavar="TURN_ID", help="Restrict --thread-items to one turn.")
    parser.add_argument("--items-cursor", default="", metavar="CURSOR", help="Pagination cursor for --thread-items.")
    parser.add_argument("--items-limit", type=int, default=50, metavar="N", help="Page size for --thread-items (default 50).")
    parser.add_argument(
        "--archive-thread",
        default="",
        metavar="THREAD_ID",
        help="Call thread/archive after durable review-bundle recording and wait for thread/archived.",
    )
    parser.add_argument(
        "--unarchive-thread",
        default="",
        metavar="THREAD_ID",
        help="Explicit operator recovery only: call thread/unarchive.",
    )
    parser.add_argument(
        "--delete-thread",
        default="",
        metavar="THREAD_ID",
        help="Permanently delete the server-side thread log; never routine cleanup.",
    )
    parser.add_argument(
        "--background-terminals",
        "--list-background-terminals",
        dest="background_terminals",
        default="",
        metavar="THREAD_ID",
        help="Call thread/backgroundTerminals/list for a loaded thread.",
    )
    parser.add_argument("--background-cursor", default="", metavar="CURSOR", help="Pagination cursor for --list-background-terminals.")
    parser.add_argument("--background-limit", type=int, default=50, metavar="N", help="Page size for --list-background-terminals (default 50).")
    parser.add_argument(
        "--clean-background-terminals",
        default="",
        metavar="THREAD_ID",
        help="Call thread/backgroundTerminals/clean to stop all background terminals for a loaded thread.",
    )
    parser.add_argument(
        "--terminate-background-terminal",
        nargs=2,
        default=None,
        metavar=("THREAD_ID", "PROCESS_ID"),
        help="Call thread/backgroundTerminals/terminate for one app-server process ID.",
    )
    parser.add_argument(
        "--unsubscribe-thread",
        default="",
        metavar="THREAD_ID",
        help="Call thread/unsubscribe for this connection; use --unload-thread for the complete teardown flow.",
    )
    parser.add_argument(
        "--interrupt-turn",
        nargs=2,
        default=None,
        metavar=("THREAD_ID", "TURN_ID"),
        help="Call turn/interrupt for an in-flight turn.",
    )
    parser.add_argument(
        "--steer-turn",
        nargs=3,
        default=None,
        metavar=("THREAD_ID", "TURN_ID", "PROMPT"),
        help="Call turn/steer for the specified active turn without resuming the thread or starting a new turn.",
    )
    parser.add_argument(
        "--wait-turn",
        nargs=2,
        default=None,
        metavar=("THREAD_ID", "TURN_ID"),
        help="Poll persisted turn state until terminal and print normalized JSON without resuming the thread.",
    )
    parser.add_argument(
        "--wait-turn-timeout",
        type=float,
        default=DEFAULT_WAIT_TURN_TIMEOUT,
        metavar="SECONDS",
        help="Overall --wait-turn deadline in seconds (default: 300; 0 disables it).",
    )
    parser.add_argument(
        "--wait-turn-poll-interval",
        type=float,
        default=DEFAULT_WAIT_TURN_POLL_INTERVAL,
        metavar="SECONDS",
        help="Seconds between persisted-state reads for --wait-turn (default: 1).",
    )
    parser.add_argument(
        "--unload-thread",
        default="",
        metavar="THREAD_ID",
        help="Interrupt active turns, clean background terminals, unsubscribe, and wait for the no-subscriber unload grace period.",
    )
    parser.add_argument(
        "--unload-grace-period",
        type=float,
        default=DEFAULT_UNLOAD_GRACE_PERIOD,
        metavar="SECONDS",
        help="Seconds to wait after --unload-thread unsubscribes (default: 1800; 0 skips the wait).",
    )
    parser.add_argument(
        "--set-thread-name",
        nargs=2,
        default=None,
        metavar=("THREAD_ID", "NAME"),
        help="Call thread/name/set; NAME is user-facing correlation only.",
    )
    parser.add_argument("--include-turns", action="store_true", help="Include turns for --read-thread.")
    parser.add_argument("--filter-cwd", action="append", default=[], help="thread/list cwd filter; repeat for multiple paths.")
    parser.add_argument("--filter-title", default="", help="thread/list title filter.")
    parser.add_argument("--threads-cursor", default="", metavar="CURSOR", help="Pagination cursor for --list-threads.")
    parser.add_argument("--threads-limit", type=int, default=50, metavar="N", help="Page size for --list-threads (default 50).")
    parser.add_argument(
        "--threads-sort-key",
        choices=("created_at", "updated_at", "recency_at", "section_position"),
        default="updated_at",
    )
    parser.add_argument("--threads-sort-direction", choices=("asc", "desc"), default="desc")
    parser.add_argument("--model-provider", action="append", default=[], help="Repeatable thread/list modelProviders filter.")
    parser.add_argument("--source-kind", action="append", default=[], help="Repeatable thread/list sourceKinds filter.")
    parser.add_argument("--archived", action="store_true", help="List archived threads only.")
    parser.add_argument("--use-state-db-only", action="store_true", help="Set thread/list useStateDbOnly=true.")
    parser.add_argument("--parent-thread-id", default="", metavar="THREAD_ID")
    parser.add_argument("--ancestor-thread-id", default="", metavar="THREAD_ID")
    parser.add_argument("--updated-after", default="", help="thread/list updatedAt lower bound.")
    parser.add_argument("--updated-before", default="", help="thread/list updatedAt upper bound.")
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(main())
