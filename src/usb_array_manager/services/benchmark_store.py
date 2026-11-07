from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from usb_array_manager.models.benchmark_result import BenchmarkResult
from usb_array_manager.services.state_file import StateFile, StateSnapshot

SCHEMA_VERSION = 1


class BenchmarkStoreError(RuntimeError):
    """Raised when saved benchmark results cannot be read or written."""


def default_benchmark_results_path() -> Path:
    return Path.home() / "Documents" / "USBArrayManager" / "benchmark_results.json"


class BenchmarkStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_benchmark_results_path()

    def load_all(self) -> dict[int, BenchmarkResult]:
        try:
            data = StateFile(self.path).read({"schema_version": SCHEMA_VERSION, "results": {}})
            if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
                raise ValueError("unsupported schema")
            raw_results = data.get("results")
            if not isinstance(raw_results, dict):
                raise ValueError("missing results")
            results: dict[int, BenchmarkResult] = {}
            for slot, raw_result in raw_results.items():
                if not isinstance(raw_result, dict):
                    continue
                result = BenchmarkResult.from_dict(raw_result)
                if result.measurement_method_version == 2:
                    results[int(slot)] = result
            return data.project(results)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as error:
            raise BenchmarkStoreError(
                f"Could not read benchmark results: {self.path}"
            ) from error

    def save(self, result: BenchmarkResult) -> None:
        results = self.load_all()
        results[result.slot] = result
        self._save_all(results)

    def remove_slots(self, *slots: int) -> None:
        results = self.load_all()
        changed = False
        for slot in slots:
            if results.pop(slot, None) is not None:
                changed = True
        if changed:
            self._save_all(results)

    def _save_all(self, results: dict[int, BenchmarkResult]) -> None:
        if not isinstance(results, StateSnapshot):
            raise BenchmarkStoreError("Missing benchmark state revision; reload before saving.")
        data: dict[str, Any] = {
            **results._root,
            "schema_version": SCHEMA_VERSION,
            "results": {
                str(slot): {
                    **(results._root["results"][str(slot)]
                       if isinstance(results._root.get("results", {}).get(str(slot)), dict) else {}),
                    **results[slot].to_dict(),
                } for slot in sorted(results)
            },
        }
        try:
            StateFile(self.path).commit(results, data)
        except OSError as error:
            raise BenchmarkStoreError(
                f"Could not save benchmark results: {self.path}: {error}"
            ) from error
