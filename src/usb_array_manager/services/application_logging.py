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
from datetime import datetime

_logger = logging.getLogger("usb_array_manager")
_session = None
_guard = threading.local()
_operation = contextvars.ContextVar("usb_log_operation", default="-")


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
                    extra={"operation": _operation.get()})
    except Exception as error:
        _session.error = f"Diagnostic logging failed: {_text(error)}"
    finally:
        _guard.active = False


def log_exception(category, message, error=None):
    error = error if error is not None else sys.exc_info()[1]
    try:
        detail = "".join(traceback.format_exception(type(error), error, error.__traceback__)) if error else traceback.format_exc()
        seen = set()
        cause = error
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            if getattr(cause, "details", None):
                detail += "\nDiagnostic details:\n" + _text(cause.details)
            cause = cause.__cause__ or cause.__context__
        log_event(category, _text(message) + "\n" + detail, logging.ERROR)
    except Exception:
        log_event(category, _text(message) + ": " + _text(error), logging.ERROR)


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
        token = _operation.set(_operation.get() if _operation.get() != "-" else uuid.uuid4().hex[:12])
        name = function.__module__ + "." + function.__qualname__
        started = time.perf_counter()
        try:
            log_event(name, f"START args={_safe_repr(args)} kwargs={_safe_repr(kwargs)}")
            result = function(*args, **kwargs)
        except BaseException as error:
            log_exception(name, f"FAILED after {time.perf_counter() - started:.3f}s", error)
            raise
        else:
            log_event(name, f"COMPLETE after {time.perf_counter() - started:.3f}s; result={_safe_repr(result)}")
            return result
        finally:
            _operation.reset(token)
    return run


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
                record.operation = _operation.get()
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
        self._restore = []
        self._fatal_file = None
        self.directory = Path(directory)
        self.stem = "USB_Array_Manager_" + datetime.now().astimezone().strftime("%Y%m%d_%H%M%S") + f"_pid{os.getpid()}_" + uuid.uuid4().hex[:12]
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.handler = _ArchiveHandler(self.directory, self.stem, max_bytes, self)
            self.handler.setFormatter(logging.Formatter(
                "%(asctime)s.%(msecs)03d %(levelname)s pid=%(process)d thread=%(threadName)s/%(thread)d op=%(operation)s %(name)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S"))
        except Exception as error:
            self.error = "Permanent logging unavailable: " + _text(error)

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
        for restore in reversed(self._restore):
            try:
                restore()
            except Exception:
                pass
        if self.handler:
            self.handler.close()
        if self._fatal_file:
            self._fatal_file.close()
        _session = None


def start_logging(directory=None, *, install_hooks=True, max_bytes=10 * 1024**2):
    global _session
    if _session is not None:
        return _session
    session = LogSession(directory if directory is not None else default_log_directory(), max_bytes)
    _session = session
    session.install(install_hooks)
    from usb_array_manager import __version__
    log_event("Session", f"START version={__version__}; Python={sys.version}; Windows={platform.platform()}; pid={os.getpid()}; local_time={datetime.now().astimezone().isoformat()}; cwd={Path.cwd()}; executable={sys.executable}")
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
