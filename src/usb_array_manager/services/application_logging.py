"""Permanent PC diagnostics. Logging must never change a storage operation's outcome."""

from __future__ import annotations

import base64
import contextvars
import faulthandler
import functools
import json
import logging
import os
from pathlib import Path
import platform
import subprocess
import sys
import threading
import time
import traceback
import uuid
import warnings
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from usb_array_manager import __version__
from usb_array_manager.models.benchmark_result import BenchmarkResult
from usb_array_manager.models.storage_device import StorageDevice
from usb_array_manager.models.vhdx_probe import VhdxProbeResult, VhdxTogetherMember, VhdxTogetherResult
from usb_array_manager.services.structured_events import EventWriter, git_revision

_logger = logging.getLogger("usb_array_manager")
_session = None
_session_lock = threading.RLock()
_guard = threading.local()
_operation = contextvars.ContextVar("usb_log_operation", default=None)
_service_session_id = uuid.uuid4().hex


@dataclass(frozen=True)
class _Operation:
    id: str
    type: str
    slot: int | None


def _operation_id():
    current = _operation.get()
    return current.id if current else "-"


def operation_metadata():
    """Metadata shared by durable write receipts and diagnostic events."""
    return {"session_id": _session.session_id if _session else _service_session_id,
            "operation_id": _operation_id(),
            "app_version": __version__, "git_revision": _session.git_revision if _session else None}


@contextmanager
def bind_operation(operation_type, *, slot=None, operation_id=None):
    """Carry one operation ID across a worker boundary without emitting a result."""
    inherited = _operation.get()
    if inherited is not None and operation_id in (None, inherited.id):
        current = _Operation(inherited.id, inherited.type, slot if slot is not None else inherited.slot)
    else:
        current = _Operation(operation_id or uuid.uuid4().hex, operation_type, slot)
    token = _operation.set(current)
    try:
        yield current.id
    finally:
        _operation.reset(token)


def _structured(event_type, *, slot=None, precondition=None, result=None,
                cleanup=None, details=None, traceback_text=None, durable=False):
    session = _session
    if session is None or session.events is None:
        return
    try:
        op = _operation.get()
        record = {
            "schema_version": 1, "event_type": event_type, "timestamp": datetime.now(UTC).isoformat(),
            "session_id": session.session_id, "app_version": __version__, "git_revision": session.git_revision,
            "operation_id": op.id if op else uuid.uuid4().hex, "operation_type": op.type if op else event_type,
            "slot": slot if slot is not None else (op.slot if op else None), "precondition": precondition,
            "result": result, "cleanup": cleanup, "details": details, "traceback": traceback_text,
        }
        session.events.write(record, durable=durable)
    except Exception as error:
        session.error = "Cannot save structured event log: " + _text(error)


def safety_event(event_type, *, slot=None, precondition=None, result=None, cleanup=None, details=None):
    """Record an observed guard outcome. This function never evaluates a guard."""
    if _session is None:
        return
    error = sys.exc_info()[1]
    _structured(event_type, slot=slot, precondition=precondition, result=result, cleanup=cleanup,
                details=details, traceback_text=_exception_text(error) if error is not None else None,
                durable=True)


def record_diagnostic_result(command, data):
    """Keep the result printed by the CLI available after its process exits."""
    _structured("diagnostic_result", result=data, details={"command": command, "risk": "READ_ONLY"},
                durable=True)
    log_event("Diagnostic", f"{command} completed; observation status={data.get('status', 'observed')}")


@contextmanager
def operation_context(operation_type, *, slot=None, operation_id=None):
    """Correlate an explicit caller operation and its nested service calls."""
    with bind_operation(operation_type, slot=slot, operation_id=operation_id) as identifier:
        _structured("operation_started", details={"service": operation_type})
        try:
            yield identifier
        except BaseException as error:
            log_exception(operation_type, "Operation failed", error, event_type="operation_failed")
            raise
        else:
            _structured("operation_completed", result="completed", details={"service": operation_type})


def _slot_argument(function, args, kwargs):
    slot = kwargs.get("slot")
    if slot is None:
        parameters = function.__code__.co_varnames[:function.__code__.co_argcount]
        if "slot" in parameters and parameters.index("slot") < len(args):
            slot = args[parameters.index("slot")]
    if type(slot) is int and 1 <= slot <= 4:
        return slot
    for item in (*args, *kwargs.values()):
        if isinstance(item, (StorageDevice, VhdxProbeResult, VhdxTogetherMember)):
            return item.slot
    return None


def safety_failure(event_type, *, precondition):
    """Log a rejected guard while preserving its return value and original error."""
    def decorate(function):
        @functools.wraps(function)
        def guarded(*args, **kwargs):
            if _session is None:
                return function(*args, **kwargs)
            name = function.__module__ + "." + function.__qualname__
            with bind_operation(name, slot=_slot_argument(function, args, kwargs)):
                try:
                    result = function(*args, **kwargs)
                except Exception as error:
                    _structured(event_type, precondition=precondition, result="blocked",
                                details={"reason": _text(error)}, traceback_text=_exception_text(error),
                                durable=True)
                    raise
                _structured("precondition_passed", precondition=precondition, result="passed",
                            details={"service": name})
                return result
        return guarded
    return decorate


def default_log_directory() -> Path:
    return Path.home() / "Documents" / "USBArrayManager" / "logs"


def _text(value):
    if isinstance(value, bytes):
        if value.startswith((b"\xff\xfe", b"\xfe\xff")):
            return value.decode("utf-16", errors="backslashreplace")
        if b"\x00" in value[:100]:
            return value.decode("utf-16-le", errors="backslashreplace")
        return value.decode("utf-8-sig", errors="backslashreplace")
    try:
        return str(value)
    except Exception:
        return "<unprintable diagnostic>"


def log_event(category, message, level=logging.INFO):
    if _session is None or getattr(_guard, "active", False):
        return
    _guard.active = True
    try:
        _logger.log(level, "%s: %s", _text(category), _text(message),
                    extra={"operation": _operation_id()})
    except Exception as error:
        _session.error = f"Diagnostic logging failed: {_text(error)}"
    finally:
        _guard.active = False


def _exception_text(error):
    try:
        detail = "".join(traceback.format_exception(type(error), error, error.__traceback__)) if error else traceback.format_exc()
        seen = set()
        cause = error
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            if getattr(cause, "details", None):
                detail += "\nDiagnostic details:\n" + _text(cause.details)
            cause = cause.__cause__ or cause.__context__
        return detail
    except Exception:
        return _text(error)


def log_exception(category, message, error=None, *, event_type="exception"):
    error = error if error is not None else sys.exc_info()[1]
    detail = _exception_text(error)
    with bind_operation(category):
        log_event(category, _text(message) + "\n" + detail, logging.ERROR)
        _structured(event_type, result="failed", traceback_text=detail, durable=True,
                    details={"service": _text(category), "message": _text(message),
                             "exception_type": type(error).__name__ if error else None})


def logged_callback(category, callback):
    def report(*args, **kwargs):
        log_event(category, " | ".join(_text(value) for value in args))
        if callback is not None:
            return callback(*args, **kwargs)
        return None
    return report


def logged_operation(function):
    @functools.wraps(function)
    def run(*args, **kwargs):
        if _session is None:
            return function(*args, **kwargs)
        name = function.__module__ + "." + function.__qualname__
        with bind_operation(name, slot=_slot_argument(function, args, kwargs)):
            started = time.perf_counter()
            try:
                log_event(name, f"START args={_safe_repr(args)} kwargs={_safe_repr(kwargs)}")
                _structured("operation_started", details={"service": name})
                result = function(*args, **kwargs)
            except BaseException as error:
                log_exception(name, f"FAILED after {time.perf_counter() - started:.3f}s",
                              error, event_type="operation_failed")
                raise
            log_event(name, f"COMPLETE after {time.perf_counter() - started:.3f}s; result={_safe_repr(result)}")
            _record_return(name, result, time.perf_counter() - started)
            return result
    return run


def _record_return(name, value, elapsed):
    """Record business outcomes (some services return failures instead of raising)."""
    try:
        slot, cleanup, result = None, None, "completed"
        if isinstance(value, BenchmarkResult):
            slot, result = value.slot, value.to_dict()
        elif isinstance(value, VhdxProbeResult):
            slot = value.slot
            cleanup = {"status": value.cleanup_status, "leftover_path": value.leftover_path}
            result = {"status": value.status, "explanation": value.explanation, "blockers": value.blockers,
                      "benchmark": asdict(value.benchmark) if value.benchmark else None}
        elif isinstance(value, VhdxTogetherResult):
            result = {"status": value.status, "explanation": value.explanation,
                      "simultaneous_verified": value.simultaneous_verified}
            cleanup = [{"slot": member.slot, "status": member.cleanup_status,
                        "leftover_path": member.leftover_path, "may_remain_attached": member.may_remain_attached}
                       for member in value.members]
        elif isinstance(value, dict) and ("status" in value or "state" in value):
            result = {k: value[k] for k in ("status", "state", "message") if k in value}
        elif type(value) is bool:
            result = value
        elif type(value) is str and len(value) <= 512:
            result = value
        status = (result.get("status") or result.get("state")) if isinstance(result, dict) else None
        failed = isinstance(status, str) and ("FAIL" in status.upper() or status.upper() in {"BLOCKED", "CLEANUP REQUIRED"})
        _structured("operation_failed" if failed else "operation_completed", slot=slot, result=result,
                    cleanup=cleanup, details={"service": name, "elapsed_ms": round(elapsed * 1000)},
                    durable=failed or cleanup is not None)
    except Exception as error:
        if _session:
            _session.error = "Cannot record operation outcome: " + _text(error)


def _safe_repr(value):
    try:
        return repr(value)
    except Exception:
        return "<unprintable diagnostic>"


def run_logged(*args, **kwargs):
    """Same subprocess contract; capture the full command, script, output and error."""
    command = args[0] if args else kwargs.get("args")
    identifier = uuid.uuid4().hex[:12]
    category = "Windows command " + identifier
    started = time.perf_counter()
    log_event(category, "START " + _safe_repr(command))
    if _session is not None:
        try:
            if isinstance(command, (list, tuple)):
                for i, flag in enumerate(command[:-1]):
                    if str(flag).lower() == "-encodedcommand":
                        log_event(category, "PowerShell script:\n" + base64.b64decode(command[i + 1]).decode("utf-16-le"))
                    if str(flag).lower() in ("-file", "/s"):
                        log_event(category, "Script file content:\n" + _text(Path(command[i + 1]).read_bytes()))
            if kwargs.get("input") is not None:
                log_event(category, "stdin:\n" + _text(kwargs["input"]))
        except Exception as error:
            log_exception(category, "Could not include optional command source", error)
    try:
        result = subprocess.run(*args, **kwargs)
    except BaseException as error:
        log_exception(category, f"FAILED after {time.perf_counter() - started:.3f}s", error)
        for stream in ("stdout", "stderr"):
            value = getattr(error, stream, None)
            if value is not None:
                log_event(category, stream + " (partial):\n" + _text(value), logging.ERROR)
        raise
    log_event(category, f"EXIT {result.returncode}; elapsed={time.perf_counter() - started:.3f}s")
    for stream in ("stdout", "stderr"):
        value = getattr(result, stream, None)
        if value is not None:
            log_event(category, stream + ":\n" + _text(value))
    return result


class _ArchiveHandler(logging.Handler):
    """A unique session, split without overwriting or deleting older parts."""
    def __init__(self, directory, stem, max_bytes, session):
        super().__init__(logging.DEBUG)
        self.directory, self.stem = directory, stem
        self.max_bytes, self.session = max_bytes, session
        self.part, self.stream, self.size = 0, None, 0
        self._open()

    def _open(self):
        self.part += 1
        path = self.directory / f"{self.stem}_part{self.part:03d}.txt"
        stream = path.open("x", encoding="utf-8", errors="backslashreplace", newline="\n")
        old, self.stream = self.stream, stream
        self.session.path, self.size = path, 0
        if old:
            old.close()

    def emit(self, record):
        try:
            if not hasattr(record, "operation"):
                record.operation = _operation_id()
            text = self.format(record) + "\n"
            count = len(text.encode("utf-8", errors="backslashreplace"))
            if self.size and self.size + count > self.max_bytes:
                self._open()
            self.stream.write(text)
            self.stream.flush()
            self.size += count
            if record.levelno >= logging.ERROR:
                os.fsync(self.stream.fileno())
        except Exception as error:
            self.session.error = "Cannot save permanent log: " + _text(error)

    def close(self):
        with _session_lock:
            self._close_session()

    def _close_session(self):
        self.acquire()
        try:
            if self.stream:
                try:
                    self.stream.flush()
                    os.fsync(self.stream.fileno())
                    self.stream.close()
                except Exception as error:
                    self.session.error = "Cannot finish permanent log: " + _text(error)
                self.stream = None
            super().close()
        finally:
            self.release()


class _Tee:
    def __init__(self, original, name):
        self.original, self.name = original, name

    def write(self, text):
        if text and text.strip():
            log_event(self.name, text.rstrip("\r\n"), logging.ERROR if self.name == "stderr" else logging.INFO)
        if self.original is not None:
            return self.original.write(text)
        return len(text)

    def flush(self):
        if self.original is not None:
            self.original.flush()

    @property
    def encoding(self):
        return getattr(self.original, "encoding", "utf-8")

    def isatty(self):
        return bool(self.original and self.original.isatty())

    def __getattr__(self, name):
        return getattr(self.original, name)


class LogSession:
    def __init__(self, directory, max_bytes):
        self.path = None
        self.error = ""
        self.handler = None
        self.events = None
        self.session_id = uuid.uuid4().hex
        self.git_revision = git_revision()
        self._restore = []
        self._fatal_file = None
        self.directory = Path(directory)
        self.stem = "USB_Array_Manager_" + datetime.now().astimezone().strftime("%Y%m%d_%H%M%S") + f"_pid{os.getpid()}_{self.session_id}"
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.handler = _ArchiveHandler(self.directory, self.stem, max_bytes, self)
            self.handler.setFormatter(logging.Formatter(
                "%(asctime)s.%(msecs)03d %(levelname)s pid=%(process)d thread=%(threadName)s/%(thread)d op=%(operation)s %(name)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S"))
        except Exception as error:
            self.error = "Permanent logging unavailable: " + _text(error)
        try:
            self.events = EventWriter(self.directory, self.stem, max_bytes)
        except Exception as error:
            self.error = (self.error + " " if self.error else "") + "Structured logging unavailable: " + _text(error)

    @property
    def events_path(self):
        return self.events.path if self.events is not None else None

    def install(self, hooks):
        root = logging.getLogger()
        for logger in (_logger, root):
            level, propagate = logger.level, logger.propagate
            logger.setLevel(logging.DEBUG)
            if logger is _logger:
                logger.propagate = False
            if self.handler:
                logger.addHandler(self.handler)
            def restore(logger=logger, level=level, propagate=propagate):
                if self.handler:
                    logger.removeHandler(self.handler)
                logger.setLevel(level)
                logger.propagate = propagate
            self._restore.append(restore)
        if not hooks:
            return
        for name in ("stdout", "stderr"):
            original = getattr(sys, name)
            setattr(sys, name, _Tee(original, name))
            self._restore.append(lambda name=name, original=original: setattr(sys, name, original))
        self._install_exception_hooks()
        previous_warning = warnings.showwarning
        def warning(message, category, filename, lineno, file=None, line=None):
            log_event("Python warning", warnings.formatwarning(message, category, filename, lineno, line))
        warnings.showwarning = warning
        self._restore.append(lambda: setattr(warnings, "showwarning", previous_warning))
        from PySide6.QtCore import qInstallMessageHandler
        def qt_message(kind, context, message):
            log_event("Qt", f"{kind} {context.file}:{context.line} {context.function}: {message}",
                      logging.ERROR if "Critical" in str(kind) or "Fatal" in str(kind) else logging.WARNING)
        previous_qt = qInstallMessageHandler(qt_message)
        self._restore.append(lambda: qInstallMessageHandler(previous_qt))
        if not faulthandler.is_enabled() and self.handler:
            try:
                self._fatal_file = (self.directory / f"{self.stem}_crash.txt").open("x", encoding="utf-8")
                faulthandler.enable(file=self._fatal_file, all_threads=True)
                self._restore.append(faulthandler.disable)
            except Exception as error:
                log_exception("Crash logging", "Native crash tracing unavailable", error)

    def _install_exception_hooks(self):
        for owner, name in ((sys, "excepthook"), (threading, "excepthook"), (sys, "unraisablehook")):
            original = getattr(owner, name)
            def hook(*args, name=name, original=original):
                error = args[1] if name == "excepthook" and len(args) == 3 else args[0].exc_value
                log_exception(name, "Uncaught exception", error)
                # Preserve normal console behaviour without recording the same traceback twice.
                _guard.active = True
                try:
                    original(*args)
                finally:
                    _guard.active = False
            setattr(owner, name, hook)
            self._restore.append(lambda owner=owner, name=name, original=original: setattr(owner, name, original))

    def close(self):
        global _session
        if _session is not self:
            return
        log_event("Session", "END - orderly shutdown")
        with bind_operation("session", operation_id=self.session_id):
            _structured("session_ended", result="closed", durable=True)
        for restore in reversed(self._restore):
            try:
                restore()
            except Exception:
                pass
        if self.handler:
            self.handler.close()
        if self.events:
            try:
                self.events.close()
            except Exception as error:
                self.error = "Cannot finish structured log: " + _text(error)
        if self._fatal_file:
            self._fatal_file.close()
        _session = None


def start_logging(directory=None, *, install_hooks=True, max_bytes=10 * 1024**2):
    global _session
    with _session_lock:
        if _session is not None:
            return _session
        session = LogSession(directory if directory is not None else default_log_directory(), max_bytes)
        _session = session
        session.install(install_hooks)
        log_event("Session", f"START version={__version__}; session={session.session_id}; git={session.git_revision}; Python={sys.version}; Windows={platform.platform()}; pid={os.getpid()}; local_time={datetime.now().astimezone().isoformat()}; cwd={Path.cwd()}; executable={sys.executable}")
        with bind_operation("session", operation_id=session.session_id):
            _structured("session_started", result="started", details={"pid": os.getpid()}, durable=True)
        return session


def log_path():
    return _session.path if _session is not None else None


def logging_status():
    if _session is None:
        return "Permanent log is not started."
    return _session.error or f"Permanent log: {_session.path}"


def record_saved_state(directory):
    """Read PC metadata once at startup; never inspect or mutate USB artifacts."""
    for name in ("slots.json", "host_preparation.json", "production_vhdx.json", "raid10_plan.json", "benchmark_results.json"):
        path = Path(directory) / name
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                log_event("Saved state snapshot " + name, json.dumps(data, ensure_ascii=False, indent=2))
        except Exception as error:
            log_exception("Saved state snapshot", f"Unable to read {path}", error)
