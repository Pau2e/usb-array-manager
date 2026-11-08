"""Machine-readable, read-only diagnostics. Also available as usb-array-diagnostics."""

import json
import sys
from datetime import UTC, datetime

from usb_array_manager import __version__
from usb_array_manager.services.application_logging import (
    operation_context,
    record_diagnostic_result,
    start_logging,
)
from usb_array_manager.services.runtime_diagnostics import (
    DIAGNOSTIC_COMMANDS,
    RuntimeDiagnostics,
)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args in (["-h"], ["--help"]):
        print("Usage: usb-array-diagnostics <command>\nRead-only commands: " + ", ".join(DIAGNOSTIC_COMMANDS))
        return 0

    command = args[0] if len(args) == 1 and args[0] in DIAGNOSTIC_COMMANDS else None
    response = {
        "schema_version": 1, "app_version": __version__, "timestamp": datetime.now(UTC).isoformat(),
        "command": command, "risk": "READ_ONLY" if command else None,
        "session_id": None, "operation_id": None, "git_revision": None, "logs": None,
        "ok": False, "data": None, "error": None,
    }
    if not command:
        response["error"] = {"type": "invalid_command", "message": "Choose one of: " + ", ".join(DIAGNOSTIC_COMMANDS)}
        print(json.dumps(response))
        return 2

    session = start_logging(install_hooks=False)
    try:
        response.update(session_id=session.session_id, git_revision=session.git_revision)
        with operation_context(f"diagnostics.{command}") as operation_id:
            response["operation_id"] = operation_id
            data = RuntimeDiagnostics().run(command)
            # Reject values that cannot be represented in interoperable JSON.
            json.dumps(data, allow_nan=False)
            record_diagnostic_result(command, data)
            response.update(ok=True, data=data)
    except Exception as error:  # noqa: BLE001 - convert service failures to the public JSON contract.
        response["error"] = {"type": type(error).__name__, "message": str(error)}
    finally:
        session.close()
        response["logs"] = {"text": str(session.path) if session.path else None,
                            "events": str(session.events_path) if session.events_path else None,
                            "error": session.error or None}
    print(json.dumps(response, allow_nan=False))
    return 0 if response["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
