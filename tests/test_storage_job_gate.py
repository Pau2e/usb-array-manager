import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from usb_array_manager.services.production_windows import ps_quote
from usb_array_manager.services.storage_deployment_windows import WindowsDeploymentRunner


class StorageJobGateTests(unittest.TestCase):
    def gate_script(self):
        runner = object.__new__(WindowsDeploymentRunner)
        runner._query = Mock(return_value=True)
        self.assertIs(runner.no_storage_jobs(), True)
        runner._query.assert_called_once()
        self.assertEqual(runner._query.call_args.kwargs, {})
        return runner._query.call_args.args[0]

    def powershell(self, script):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "mock-storage-jobs.ps1"
            path.write_text(script, encoding="utf-8-sig")
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive",
                 "-ExecutionPolicy", "Bypass", "-File", str(path)],
                capture_output=True, timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return json.loads(result.stdout.decode("utf-8-sig"))

    def successful_job(self):
        return dict(Name="CreateVirtualDisk", JobState="Completed", PercentComplete=100,
                    OperationalStatus=["Completed", "OK"], ErrorCode=0, ErrorDescription=None)

    def test_only_empty_or_all_clearly_successful_jobs_are_safe(self):
        completed = self.successful_job()
        reversed_status = dict(completed, OperationalStatus=["OK", "Completed"], ErrorDescription="")
        cases = [
            dict(name="no jobs", jobs=[], expected=True),
            dict(name="retained CreateVirtualDisk success", jobs=[completed], expected=True),
            dict(name="all successful retained jobs", jobs=[completed, reversed_status], expected=True),
        ]
        for state in ("New", "Starting", "Running", "Suspended", "ShuttingDown", "Service",
                      "QueryPending", "Terminated", "Killed", "Exception", "Failed", "Canceled",
                      "Unknown", "completed", "Completed ", None, 7, ["Completed"], {}):
            job = dict(completed, JobState=state)
            cases.append(dict(name=f"state {state!r}", jobs=[job], expected=False))
            cases.append(dict(name=f"success coexists with {state!r}",
                              jobs=[completed, job], expected=False))
        for field, values in (
            ("PercentComplete", (None, 0, 99, 101, "100", True, [100], {})),
            ("ErrorCode", (None, 1, -1, "0", False, [0], {})),
            ("OperationalStatus", (None, [], ["Completed"], ["OK"], ["Completed", "Completed"],
                                   ["Completed", "Error"], ["Completed", "Degraded"],
                                   ["Completed", "Unknown"], ["Completed", "ok"],
                                   ["Completed", "OK", "Error"], ["Completed", None],
                                   [17, 2], "Completed, OK", [["Completed"], "OK"])),
            ("ErrorDescription", ("Provider failure", " ", 0, False, [], {})),
        ):
            for value in values:
                cases.append(dict(name=f"{field} {value!r}",
                                  jobs=[dict(completed, **{field: value})], expected=False))
        for field in ("JobState", "PercentComplete", "OperationalStatus", "ErrorCode", "ErrorDescription"):
            job = copy.deepcopy(completed)
            del job[field]
            cases.append(dict(name=f"missing {field}", jobs=[job], expected=False))
        for malformed in ({}, "Completed", 100):
            cases.append(dict(name=f"malformed job {malformed!r}", jobs=[malformed], expected=False))

        # Get-StorageJob is replaced before executing the gate; no storage is read or changed.
        script = (
            "$ErrorActionPreference='Stop'\n"
            "$cases=ConvertFrom-Json " + ps_quote(json.dumps(cases)) + "\n"
            "function Get-StorageJob {$script:mockJobs}\n"
            "$results=@(foreach($case in $cases){\n"
            "    $script:mockJobs=$case.jobs\n"
            "    $answer=& {\n" + self.gate_script() + "\n}\n"
            "    [pscustomobject]@{name=$case.name; safe=(ConvertFrom-Json $answer)}\n"
            "})\nConvertTo-Json -InputObject $results -Compress"
        )
        results = self.powershell(script)
        self.assertEqual(len(results), len(cases))
        for case, result in zip(cases, results):
            with self.subTest(case=case["name"]):
                self.assertEqual(result["name"], case["name"])
                self.assertIs(result["safe"], case["expected"])

    def test_native_enum_and_uint16_success_and_explicit_null_job(self):
        script = r"""
$ErrorActionPreference='Stop'
Add-Type 'public enum MockJobState {Completed=7} public enum MockOperational {OK=2, Completed=17}'
function Get-StorageJob {
    [pscustomobject]@{
        JobState=[MockJobState]::Completed; PercentComplete=[uint16]100
        OperationalStatus=@([MockOperational]::Completed,[MockOperational]::OK)
        ErrorCode=[uint16]0; ErrorDescription=$null
    }
}
$success=& {
""" + self.gate_script() + r"""
}
function Get-StorageJob {,$null}
$nullJob=& {
""" + self.gate_script() + r"""
}
ConvertTo-Json -InputObject @{
    success=(ConvertFrom-Json $success); null_job=(ConvertFrom-Json $nullJob)
} -Compress
"""
        result = self.powershell(script)
        self.assertIs(result["success"], True)
        self.assertIs(result["null_job"], False)

    def test_gate_is_read_only_and_does_not_filter_out_unfinished_jobs(self):
        # Check command names in the actual script, including nested script blocks.
        script = self.gate_script()
        commands = self.powershell(
            "$tokens=$null; $errors=$null\n"
            "$ast=[Management.Automation.Language.Parser]::ParseInput("
            + ps_quote(script) + ",[ref]$tokens,[ref]$errors)\n"
            "if($errors.Count){throw 'Gate script does not parse'}\n"
            "$commands=@($ast.FindAll({param($node) "
            "$node -is [Management.Automation.Language.CommandAst]},$true) | "
            "ForEach-Object {$_.GetCommandName()})\n"
            "ConvertTo-Json -InputObject $commands -Compress"
        )
        self.assertEqual(set(commands), {"Get-StorageJob", "KnownNumber", "ForEach-Object", "ConvertTo-Json"})
        self.assertEqual(commands.count("Get-StorageJob"), 1)
        self.assertNotIn("-JobState", script)

    def test_query_result_always_has_a_boolean_contract(self):
        runner = object.__new__(WindowsDeploymentRunner)
        for response in (True, False, None, [], {}, "true", 1):
            runner._query = Mock(return_value=response)
            with self.subTest(response=response):
                self.assertIs(runner.no_storage_jobs(), response is True)


if __name__ == "__main__":
    unittest.main()
