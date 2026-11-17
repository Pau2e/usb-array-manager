# Validation, gaps and next work

## Latest verified test status

The checkpoint report records a Windows full-suite pass for implementation revision `8c64e50` on 18 November 2026. During migration the six saved unittest results and their six ID manifests were inspected. Each ends in OK. The manifests contain **1,411 distinct tests from 106 modules**. Fresh unittest discovery during migration matched the saved ID union exactly, with zero missing or extra tests. The group counts are 298, 198, 275, 241, 163 and 236. The local artifacts are under `%LOCALAPPDATA%\Temp\usb-v085-full-reconcile-718f72a9c02a4abc91d604f46b1e6a86`. They may expire. The tracked [v0.8.5 report](../v0.8.5-report.md) records the run, group timings, isolation and static checks.

**Fresh migration checks:** `test_simple_array_recovery` and `test_mode_change_receipts` passed, 26 tests in 92.402 s. Critical Ruff and Python compilation passed. The migration did not repeat the multi-process full suite. The full-run harness suppressed only GUI feedback sound and retained the suites’ existing Windows/native mocks. Hardware evidence is documented [separately](HARDWARE_EVIDENCE.md).

## Test workflow

Run from the checkout root with a Python 3.12 environment containing this checkout’s package, PySide6 and Ruff. The full canonical discovery command uses the test directory on the import path. The Windows native integration boundary is represented by disposable fixtures, mock providers, generated PowerShell assertions and targeted native checks. A green suite cannot establish that Windows will expose a real device identically after a new boot.

```powershell
$python = '.\.venv\Scripts\python.exe'
$env:PYTHONPATH = 'src;tests'
& $python -m unittest test_simple_array_recovery test_mode_change_receipts
& $python -m unittest test_array_recovery test_array_recovery_windows test_recovery_continuation test_recovery_volume_access
& $python -m unittest test_physical_identity_reconciliation test_storage_deployment test_mutation_receipts test_mode_change_reconciliation
& $python -m unittest test_runtime_diagnostics test_diagnostics_cli test_application_logging test_array_recovery_ui
& $python -m unittest discover -s tests -v
& $python -m pip install ruff
& $python -m ruff check src tests --select E9,F63,F7,F82
& $python -m compileall -q src tests
git -c core.safecrlf=false diff --check
```

When reproducing the long Windows run, distribute sorted `test_*.py` modules with indices `group::6` across groups 0–5. Collect individual test IDs and verify their union against fresh discovery, with every process successful. This avoids treating six individually green but overlapping subsets as full coverage.

| Change area | Cases to retain or add |
|---|---|
| Identity and restart | Correct four attached, all detached, one already attached, changed numbers/letters, occupied preferred letter, same-model substitute, missing/foreign file, stale attachment, unrelated pool. |
| History and failures | Crash between durable intent, native return and verified commit. Uncertain save, stale revision, repeated dispatch, pending log replay, unavailable/busy job, old generation and tampered lineage. |
| Layout and Windows | Exact Fixed geometry/provider limits, pooled members without MSFT_Disk, missing volume row only under exact exclusive native lock, narrow old-receipt compatibility, externally changed topology. |
| User interface and diagnostics | Tab switching cannot queue work. One follow-up after a confirmed action. Disabled actions reveal the blocker. Diagnostics create correlated local logs without touching target storage. Disconnect preparation performs zero storage mutations. |
| Inherited gates | Keep the exact **8192 MiB** disposable capability probe, shared cleanup gate, protected hosts, exact ownership and distinct disposable/production paths. Run legacy v0.8.4 suites alongside new-layout regressions. |

## Remaining risks and next steps

1. **First task on the host:** repeat read-only `operations` and `recovery`, compare the four owned images, live proof, Simple geometry and final GUID with [the dated baseline](HARDWARE_EVIDENCE.md), and record the session and boot. If a different generation is found, document it before proposing changes. At the handoff inspection this baseline passed.
2. **First missing acceptance:** a human-approved, backed-up reboot/reconnect test on the 96 GiB Simple generation. The boot in the handoff evidence predates the layout change. The old mirror's reboot and external-file hash prove a different generation. No repeat or hot removal is implied by this handoff.
3. **Evidence size and latency:** the PC journal was 45,848,660 bytes and deployment document 2,366,159 bytes at inspection. Logs contain repeated nested snapshots and rotated parts. Measure diagnostic and UI latency with disposable representative state before designing changes. Pruning, rewriting or deduplicating existing validated receipts could invalidate ancestry.
4. **Four-device scope:** missing-member/degraded reporting is supported. Member replacement, automatic rebuild, filesystem repair, eight-drive scaling, unattended startup reattachment and executable safe eject are outside the verified workflow. Previously observed slot-4 instability and USB throughput have no root cause established by this handoff. Do not promise Minecraft or other workload performance from a synthetic sequential benchmark.
5. **Migration boundary:** the raw PC records, local backup files, installed software, operator permissions and USB hardware are local dependencies. A different PC can develop and run mocked tests. Recovering the production array on a different Windows installation has no acceptance evidence here. Arrange transfer of any sensitive evidence separately if required.

## Staged manual acceptance for Simple

- **Baseline:** operator closes applications using the final volume, verifies an independent backup of valuable data, confirms current GUID and records `operations` and `recovery`. Choose a known file and record its size and SHA-256 outside the array. PowerShell `Get-FileHash -Algorithm SHA256 -LiteralPath <actual-file>` reads the file. Any copy onto the array is a separate user-directed operation.
- **Process restart:** operator closes and relaunches the idle GUI. Inspect once. Compare all four identities, exact pool, virtual disk, volume GUID and file checksum.
- **Orderly reboot:** operator chooses the time and initiates Windows restart. Inspect read-only first. If detached, follow only the freshly offered, specifically approved recovery actions in [the runbook](OPERATIONS.md). A changed letter can be valid. Treat a blocker as a test result and preserve its operation ID.
- **Cold reconnect in a separate trial:** use complete shutdown before unplugging. Reconnect the same four members before boot. Collect the same evidence. Defer live pull-under-load and deliberate failures on the single-copy volume.
- **Acceptance:** four exact original members attached and proven, same pool ID, same Simple virtual disk and geometry, same NTFS Volume GUID, matching external SHA-256, verified terminal evidence and zero new create/format/remove commands during recovery. Preserve failures as well as passes. Authorize future development separately.
