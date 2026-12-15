# Vendored from packages/telemetry-kit-py/src/estate_telemetry.py at b601b01a75fe00b3780dbe27d7fa10ee546cfff2. Edit there.
# SPDX-License-Identifier: Apache-2.0
"""Estate telemetry kit, Python core (standard library only, Python 3.9+).

Implements docs/telemetry-standard.md sections 1-4: JSON log records, correlation ids,
/healthz bodies, job.finished records, and the contract checks the fixtures exercise.
This is a single vendorable file with no relative imports. Never edit a vendored copy.
"""
from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
import math
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    TextIO,
    Tuple,
    Union,
)

__all__ = [
    "LEVELS", "NOTICE", "RUN_HEADER", "REQUEST_HEADER",
    "RecordFormatter", "configure",
    "Correlation", "current", "bind", "from_headers", "outbound_headers", "CorrelationMiddleware",
    "Check", "Health", "freshness",
    "JobRun", "job",
    "check_record", "check_job_finished", "check_healthz",
]

LEVELS = ("debug", "info", "notice", "warn", "error", "fault")
NOTICE = 25
logging.addLevelName(NOTICE, "NOTICE")

RUN_HEADER = "X-Anneal-Run"
REQUEST_HEADER = "X-Request-ID"

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")

_LEVEL_NUMBERS = {"debug": 10, "info": 20, "notice": NOTICE, "warn": 30, "error": 40, "fault": 50}

# Attributes every LogRecord carries; anything else came in through `extra`.
_STANDARD_ATTRS = set(logging.LogRecord("n", 0, "p", 0, "m", (), None).__dict__) | {
    "message", "asctime", "taskName",
}
_RESOURCE_FIELDS = ("service", "owner", "host", "version")
_RESERVED = {"time", "level", "msg", *_RESOURCE_FIELDS, "event", "run_id", "request_id", "link"}


def _level_name(levelno: int) -> str:
    if levelno >= 50:
        return "fault"
    if levelno >= 40:
        return "error"
    if levelno >= 30:
        return "warn"
    if levelno >= NOTICE:
        return "notice"
    if levelno >= 20:
        return "info"
    return "debug"


def _iso(dt: datetime) -> str:
    """RFC 3339 UTC with milliseconds and Z."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (dt.microsecond // 1000)


def _iso_from_epoch(created: float) -> str:
    total_ms = int(round(created * 1000))
    seconds, ms = divmod(total_ms, 1000)
    dt = datetime.fromtimestamp(seconds, timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % ms


def _flat(value: Any) -> Any:
    """Reduce an attribute to a string, number or boolean; None means omit."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return value if value != "" else None
    if isinstance(value, (dict, list, tuple)):
        try:
            text = json.dumps(value, default=str, sort_keys=True)
        except (TypeError, ValueError):
            text = str(value)
        return text or None
    text = str(value)
    return text if text != "" else None


# --------------------------------------------------------------------------- correlation

@dataclass(frozen=True)
class Correlation:
    run_id: Optional[str]
    request_id: Optional[str]


_NONE = Correlation(None, None)
_current: "contextvars.ContextVar[Correlation]" = contextvars.ContextVar("estate_correlation", default=_NONE)


def current() -> Correlation:
    return _current.get()


@contextmanager
def bind(c: Correlation) -> Iterator[Correlation]:
    token = _current.set(c)
    try:
        yield c
    finally:
        _current.reset(token)


def _valid_id(value: Any) -> Optional[str]:
    if isinstance(value, str) and _ID_RE.match(value):
        return value
    return None


def from_headers(headers: Mapping[str, str], *, mint: bool = True) -> Correlation:
    """Read ids from headers only (never the environment). Names are case-insensitive."""
    lowered = {str(k).lower(): v for k, v in headers.items()}
    run_id = _valid_id(lowered.get(RUN_HEADER.lower()))
    request_id = _valid_id(lowered.get(REQUEST_HEADER.lower()))
    if request_id is None and mint:
        request_id = str(uuid.uuid4())
    return Correlation(run_id, request_id)


def outbound_headers() -> Dict[str, str]:
    c = current()
    out: Dict[str, str] = {}
    if c.run_id:
        out[RUN_HEADER] = c.run_id
    if c.request_id:
        out[REQUEST_HEADER] = c.request_id
    return out


# --------------------------------------------------------------------------- records

class RecordFormatter(logging.Formatter):
    def __init__(self, *, service: Optional[str] = None, owner: Optional[str] = None,
                 version: Optional[str] = None, host: Optional[str] = None) -> None:
        super().__init__()
        self._resource = {"service": service, "owner": owner, "host": host, "version": version}

    def format(self, record: logging.LogRecord) -> str:
        out: Dict[str, Any] = {
            "time": _iso_from_epoch(record.created),
            "level": _level_name(record.levelno),
            "msg": record.getMessage(),
        }
        extras = {k: v for k, v in record.__dict__.items()
                  if k not in _STANDARD_ATTRS and not k.startswith("_")}
        for name in _RESOURCE_FIELDS:
            value = _flat(extras.get(name, self._resource[name]))
            if value is not None:
                out[name] = value
        corr = current()
        values = {
            "event": extras.get("event"),
            "run_id": extras.get("run_id", corr.run_id),
            "request_id": extras.get("request_id", corr.request_id),
            "link": extras.get("link"),
        }
        for name, raw in values.items():
            value = _flat(raw)
            if value is not None:
                out[name] = value
        for key, raw in extras.items():
            if key in _RESERVED:
                continue
            value = _flat(raw)
            if value is not None:
                out[key] = value
        if record.exc_info and record.exc_info[0] is not None:
            out["error.type"] = record.exc_info[0].__name__
            out["error.stack"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def configure(*, service: str, owner: Optional[str] = None, version: Optional[str] = None,
              stream: Optional[TextIO] = None, level: str = "info") -> logging.Logger:
    """Replace the root logger's handlers with one JSON-lines handler."""
    if level not in _LEVEL_NUMBERS:
        raise ValueError("unknown level: %s" % level)
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(RecordFormatter(service=service, owner=owner, version=version))
    root.addHandler(handler)
    root.setLevel(_LEVEL_NUMBERS[level])
    return root


# --------------------------------------------------------------------------- ASGI middleware

class CorrelationMiddleware:
    """Pure ASGI: binds ids from headers, echoes x-request-id, logs one http.request record."""

    def __init__(self, app: Any, *, logger: Optional[logging.Logger] = None,
                 quiet_paths: Iterable[str] = ("/healthz", "/health", "/metrics")) -> None:
        self.app = app
        self.logger = logger if logger is not None else logging.getLogger("estate_telemetry.http")
        self.quiet_paths = frozenset(quiet_paths)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = {}
        for name, value in scope.get("headers") or []:
            headers[name.decode("latin-1").lower()] = value.decode("latin-1")
        corr = from_headers(headers)
        path = str(scope.get("path", "")).split("?", 1)[0]
        method = str(scope.get("method", ""))
        status = {"code": 500}
        started = time.monotonic()
        request_id = corr.request_id or ""

        async def send_wrapper(message: Any) -> None:
            if message.get("type") == "http.response.start":
                status["code"] = int(message.get("status", 200))
                kept = [(k, v) for k, v in message.get("headers") or []
                        if k.lower() != b"x-request-id"]
                kept.append((b"x-request-id", request_id.encode("latin-1")))
                message = dict(message)
                message["headers"] = kept
            await send(message)

        with bind(corr):
            try:
                await self.app(scope, receive, send_wrapper)
            finally:
                level = logging.DEBUG if path in self.quiet_paths else logging.INFO
                self.logger.log(level, "%s %s", method, path, extra={
                    "event": "http.request",
                    "method": method,
                    "path": path,
                    "status": status["code"],
                    "ms": int(round((time.monotonic() - started) * 1000)),
                })


# --------------------------------------------------------------------------- health

Status = Literal["ok", "degraded", "down"]
_RANK = {"ok": 0, "degraded": 1, "down": 2}


@dataclass(frozen=True)
class Check:
    name: str
    status: "Status"
    detail: Optional[str] = None
    at: Optional[datetime] = None


def _clean_detail(detail: Any) -> Optional[str]:
    if not isinstance(detail, str):
        return None
    text = " ".join(detail.split())
    return text[:64] or None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Health:
    def __init__(self, *, service: str, version: str,
                 checks: Sequence[Tuple[str, Callable[[], Union[Check, Awaitable[Check]]]]],
                 timeout_s: float = 2.0,
                 clock: Callable[[], datetime] = _utcnow) -> None:
        self.service = service
        self.version = version
        self.checks = list(checks)
        self.timeout_s = timeout_s
        self.clock = clock

    # -- result shaping
    def _shape(self, name: str, outcome: Any, now: datetime) -> Dict[str, Any]:
        if isinstance(outcome, Check) and outcome.status in _RANK:
            item: Dict[str, Any] = {"name": name, "status": outcome.status}
            detail = _clean_detail(outcome.detail)
            if detail:
                item["detail"] = detail
            item["at"] = _iso(outcome.at or now)
            return item
        return self._failed(name, "check failed", now)

    @staticmethod
    def _failed(name: str, detail: str, now: datetime) -> Dict[str, Any]:
        return {"name": name, "status": "degraded", "detail": detail, "at": _iso(now)}

    def _body(self, items: List[Dict[str, Any]], now: datetime) -> Tuple[int, Dict[str, Any]]:
        if items:
            status = max((i["status"] for i in items), key=lambda s: _RANK[s])
        else:
            status = "degraded"
        body = {
            "service": self.service,
            "version": self.version,
            "status": status,
            "checked_at": _iso(now),
            "checks": items,
        }
        return (503 if status == "down" else 200), body

    # -- sync
    def _run_sync(self, name: str, fn: Callable[[], Any]) -> Dict[str, Any]:
        box: Dict[str, Any] = {}

        def target() -> None:
            try:
                result = fn()
                if inspect.isawaitable(result):
                    async def _await() -> Any:
                        return await result
                    result = asyncio.run(_await())
                box["result"] = result
            except BaseException:  # never carry exception text out
                box["error"] = True

        thread = threading.Thread(target=target, name="health-check-" + name, daemon=True)
        thread.start()
        thread.join(self.timeout_s)
        now = self.clock()
        if thread.is_alive():
            return self._failed(name, "check timed out", now)
        if "error" in box:
            return self._failed(name, "check failed", now)
        return self._shape(name, box.get("result"), now)

    def evaluate(self) -> Tuple[int, Dict[str, Any]]:
        items = [self._run_sync(name, fn) for name, fn in self.checks]
        return self._body(items, self.clock())

    # -- async
    async def _run_async(self, name: str, fn: Callable[[], Any]) -> Dict[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = time.monotonic() + self.timeout_s
        future: "asyncio.Future[Any]" = loop.create_future()

        def settle(setter: Callable[[Any], None], value: Any) -> None:
            if not future.done():
                setter(value)

        def target() -> None:
            try:
                outcome = fn()
            except BaseException:
                outcome = _ERROR
            try:
                loop.call_soon_threadsafe(settle, future.set_result, outcome)
            except RuntimeError:
                pass  # the loop closed while a timed-out check was still running

        threading.Thread(target=target, name="health-check-" + name, daemon=True).start()
        done, _pending = await asyncio.wait({future}, timeout=max(0.0, deadline - time.monotonic()))
        if not done:
            future.cancel()
            return self._failed(name, "check timed out", self.clock())
        result = future.result()
        if result is _ERROR:
            return self._failed(name, "check failed", self.clock())
        if inspect.isawaitable(result):
            task = asyncio.ensure_future(result)
            done, _pending = await asyncio.wait({task}, timeout=max(0.0, deadline - time.monotonic()))
            if not done:
                task.cancel()
                return self._failed(name, "check timed out", self.clock())
            if task.cancelled() or task.exception() is not None:
                return self._failed(name, "check failed", self.clock())
            result = task.result()
        return self._shape(name, result, self.clock())

    async def evaluate_async(self) -> Tuple[int, Dict[str, Any]]:
        items = []
        for name, fn in self.checks:
            items.append(await self._run_async(name, fn))
        return self._body(items, self.clock())


_ERROR = object()


def freshness(name: str, sampled_at: Optional[datetime], *, interval_s: float,
              degraded_after: int = 3, down_after: Optional[int] = None,
              now: Optional[datetime] = None) -> Check:
    now = now or _utcnow()
    if sampled_at is None:
        return Check(name, "degraded", "no sample", now)
    if sampled_at.tzinfo is None:
        sampled_at = sampled_at.replace(tzinfo=timezone.utc)
    age = (now - sampled_at).total_seconds()
    if down_after is not None and age > interval_s * down_after:
        return Check(name, "down", "sample very stale", now)
    if age > interval_s * degraded_after:
        return Check(name, "degraded", "sample stale", now)
    return Check(name, "ok", None, now)


# --------------------------------------------------------------------------- jobs

class JobRun:
    def __init__(self) -> None:
        self.outcome = "ok"
        self.reason: Optional[str] = None

    def skip(self, reason: str) -> None:
        self.outcome = "skipped"
        self.reason = _clean_reason(reason, "skipped")

    def fail(self, reason: str) -> None:
        self.outcome = "failed"
        self.reason = _clean_reason(reason, "failed")


def _clean_reason(reason: Any, default: str) -> str:
    text = " ".join(str(reason).split()) if reason is not None else ""
    return text[:200] or default


@contextmanager
def job(name: str, *, logger: Optional[logging.Logger] = None) -> Iterator[JobRun]:
    """Time a job and write exactly one job.finished record. Exceptions become failed and re-raise."""
    log = logger if logger is not None else logging.getLogger("estate_telemetry.job")
    run = JobRun()
    started = time.monotonic()
    try:
        yield run
    except SystemExit as exc:
        if exc.code not in (None, 0):
            run.fail("exit %s" % (exc.code,) if isinstance(exc.code, int) else "SystemExit")
        raise
    except BaseException as exc:
        run.fail(type(exc).__name__)
        raise
    finally:
        fields: Dict[str, Any] = {
            "event": "job.finished",
            "job": name,
            "outcome": run.outcome,
            "duration_ms": int(round((time.monotonic() - started) * 1000)),
        }
        if run.outcome != "ok":
            fields["reason"] = run.reason or run.outcome
        level = {"ok": logging.INFO, "skipped": NOTICE, "failed": logging.ERROR}[run.outcome]
        log.log(level, "job finished", extra=fields)


# --------------------------------------------------------------------------- contract checks

def check_record(obj: Mapping[str, Any]) -> List[str]:
    problems: List[str] = []
    if not isinstance(obj, Mapping):
        return ["record is not an object"]
    time_value = obj.get("time")
    if not isinstance(time_value, str) or not _TIME_RE.match(time_value):
        problems.append("time must be RFC 3339 UTC with milliseconds and Z")
    else:
        try:
            datetime.strptime(time_value, "%Y-%m-%dT%H:%M:%S.%fZ")
        except ValueError:
            problems.append("time is not a real date")
    if obj.get("level") not in LEVELS:
        problems.append("level must be one of " + ", ".join(LEVELS))
    msg = obj.get("msg")
    if not isinstance(msg, str) or msg == "":
        problems.append("msg is required")
    for key, value in obj.items():
        if not isinstance(key, str) or key == "":
            problems.append("field names must be non-empty strings")
            continue
        if value is None:
            problems.append("%s is null; absent fields are omitted" % key)
        elif isinstance(value, str):
            if value == "":
                problems.append("%s is an empty string; absent fields are omitted" % key)
        elif isinstance(value, (bool, int)):
            pass
        elif isinstance(value, float):
            if not math.isfinite(value):
                problems.append("%s is not a finite number" % key)
        else:
            problems.append("%s is not a flat attribute" % key)
    for key in ("run_id", "request_id"):
        value = obj.get(key)
        if isinstance(value, str) and value != "" and not _ID_RE.match(value):
            problems.append("%s is not a valid id" % key)
    for key in _RESOURCE_FIELDS + ("event", "link"):
        value = obj.get(key)
        if value is not None and not isinstance(value, str):
            problems.append("%s must be a string" % key)
    return problems


def check_job_finished(obj: Mapping[str, Any]) -> List[str]:
    problems = check_record(obj)
    if not isinstance(obj, Mapping):
        return problems
    if obj.get("event") != "job.finished":
        problems.append("event must be job.finished")
    job_name = obj.get("job")
    if not isinstance(job_name, str) or job_name == "":
        problems.append("job is required")
    outcome = obj.get("outcome")
    if outcome not in ("ok", "failed", "skipped"):
        problems.append("outcome must be ok, failed or skipped")
    duration = obj.get("duration_ms")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration < 0:
        problems.append("duration_ms must be a non-negative number")
    has_reason = "reason" in obj
    if outcome == "ok" and has_reason:
        problems.append("reason is only for outcomes other than ok")
    if outcome in ("failed", "skipped") and not (isinstance(obj.get("reason"), str) and obj["reason"]):
        problems.append("reason is required when the outcome is not ok")
    return problems


def check_healthz(status_code: int, body: Mapping[str, Any]) -> List[str]:
    problems: List[str] = []
    if not isinstance(body, Mapping):
        return ["body is not an object"]
    for key in ("service", "version"):
        if not isinstance(body.get(key), str) or body.get(key) == "":
            problems.append("%s is required" % key)
    checked_at = body.get("checked_at")
    if not isinstance(checked_at, str) or not _TIME_RE.match(checked_at):
        problems.append("checked_at must be RFC 3339 UTC with milliseconds and Z")
    status = body.get("status")
    if status not in _RANK:
        problems.append("status must be ok, degraded or down")
    checks = body.get("checks")
    if not isinstance(checks, list):
        problems.append("checks must be a list")
        checks = []
    worst: Optional[str] = None
    for index, item in enumerate(checks):
        if not isinstance(item, Mapping):
            problems.append("checks[%d] is not an object" % index)
            continue
        label = "checks[%d]" % index
        if not isinstance(item.get("name"), str) or item.get("name") == "":
            problems.append(label + " needs a name")
        item_status = item.get("status")
        if item_status not in _RANK:
            problems.append(label + " status must be ok, degraded or down")
        elif worst is None or _RANK[item_status] > _RANK[worst]:
            worst = item_status
        if "detail" in item:
            detail = item["detail"]
            if not isinstance(detail, str) or detail == "":
                problems.append(label + " detail must be a non-empty string")
            elif "\n" in detail or "\r" in detail:
                problems.append(label + " detail must be one line")
            elif len(detail) > 64:
                problems.append(label + " detail is over 64 characters")
        if "at" in item and (not isinstance(item["at"], str) or not _TIME_RE.match(item["at"])):
            problems.append(label + " at must be RFC 3339 UTC with milliseconds and Z")
    if status in _RANK and isinstance(body.get("checks"), list):
        expected = "degraded" if not checks else worst
        if expected is not None and status != expected:
            problems.append("status must be the worst of the checks (%s)" % expected)
    if status == "down" and status_code != 503:
        problems.append("down must answer 503")
    if status in ("ok", "degraded") and status_code != 200:
        problems.append("%s must answer 200" % status)
    return problems
