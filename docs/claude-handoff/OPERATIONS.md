# Development and operator runbook

## Set up a development checkout

Use Windows PowerShell, Git and Python 3.12. The package declares Python ≥3.12 and PySide6 ≥6.7,<7. A Windows development directory outside the array works for a clone, virtual environment and test fixtures. On the original host, first check which checkout an installed editable package points to.

```powershell
git status --short --branch
git log -1 --format="%H %ci %s"
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -c "import usb_array_manager as a; print(a.__file__, a.__version__)"
.\.venv\Scripts\usb-array-diagnostics.exe --help
```

The installed entry points are `usb-array-manager` (desktop), `usb-array-detect` (detector) and `usb-array-diagnostics` (read-only JSON). For commands below, point `$python` at the development interpreter. On an existing installation first verify its source path and revision. Start the GUI in the operator’s normal approved Windows context for hardware work. A bare clone on a different PC has no production state.

## Capture a baseline

```powershell
$python = '.\.venv\Scripts\python.exe'
$ops = & $python -m usb_array_manager.diagnostics operations | ConvertFrom-Json
$ops | Select-Object ok,session_id,operation_id,git_revision,error
$ops.data | Select-Object status,@{n='pending_count';e={@($_.pending).Count}}
$view = & $python -m usb_array_manager.diagnostics recovery | ConvertFrom-Json
$view | Select-Object ok,session_id,operation_id,git_revision,error
$view.data | Select-Object status,slots,blockers,history_blockers
$view.data.live | Select-Object pool,mirror,volume | ConvertTo-Json -Depth 5
```

Check both the command envelope and domain result. Exit 0 / `ok=true` means a diagnostic returned data. It can legitimately report BLOCKED. Commands return exit 1 on a service failure and 2 on invalid input. Retain the timestamp, boot time, session and operation ID for any discrepancy. These commands write ordinary diagnostic logs on the PC. They do not authorize storage changes.

| Command | Use |
|---|---|
| `inventory`, `identity`, `health` | Current enumeration, slot/physical interpretation and health evidence. |
| `cleanup`, `vhdx-headers` | Outstanding temporary cleanup blockers and targeted non-writing header evidence. An error requires interpretation with identity and privilege context. |
| `state`, `operations` | PC state observations and validated operation summaries. Correlate pending or resolved operation IDs with the journal. |
| `backend`, `deployment`, `summary` | Backend readiness/observations, deployment and overview. Historical prerequisites are not instructions to redeploy a completed array. |
| `recovery`, `disconnect-plan` | Current recovery proof and preparation-only disconnect assessment. |

Optional Windows cross-checks are `Get-StoragePool -IsPrimordial $false`, `Get-VirtualDisk` and `Get-Volume -DriveLetter M`. Inspect IDs, geometry and health. A matching letter or friendly name by itself proves little. These commands do not replace the application's slot-to-volume proof.

## Read permanent evidence

The original account uses `Documents\USBArrayManager\logs`. Each session has a dated stem with process and session ID, numbered text parts, numbered structured JSONL parts and, where crash hooks are active, a crash text file. Default rotation threshold is 10 MiB per stream part. Read all matching parts in order. A new diagnostics invocation starts its own session. Avoid printing the full journal or all event details into a chat. Some snapshots include extensive identifiers, paths and nested history. The schemas are [diagnostics v1](../diagnostics-v1.schema.json) and [events v1](../events-v1.schema.json).

```powershell
if (-not $view.logs.events) { throw "No event log path was reported for this session." }
$logs = Split-Path -LiteralPath $view.logs.events
$session = $view.session_id
Get-ChildItem -LiteralPath $logs -Filter "*$session*"
Get-ChildItem -LiteralPath $logs -Filter "*$session*events*.jsonl" | Sort-Object Name |
    Get-Content -Encoding UTF8 | ForEach-Object { $_ | ConvertFrom-Json } |
    Where-Object event_type -eq 'array_recovery_observation' |
    Select-Object timestamp,session_id,operation_id,event_type,result
```

Use `operation_started` / `operation_completed`, `mutation_receipt`, `storage_deployment` and the operation ID for correlation. Use the durable journal for intent/terminal postconditions and the receipt validators for historical resolution. A dialog, a text log line, or the absence of a crash stack cannot substitute for those records. Earlier acceptance JSON is under `Documents\USBArrayManager\diagnostics`.

## Recovery on the original PC

1. Open **Backend / Deployment → Restart / reconnect recovery → Inspect existing array (read-only)** once. Changing tabs shows the last result. One read-only follow-up normally refreshes the view after a confirmed operation finishes or stops. If it fails or hardware changes, use Inspect again. Do not cycle buttons to obtain M:.
2. **RECOVERED** requires the current array proof. Verify the actual NTFS Volume GUID and letter. **READY TO REATTACH** makes **Review reattaching exact existing members** available for proven detached members. The operator checks the exact targets and supplies the displayed acknowledgement and phrase. The service revalidates before dispatch.
3. **ACCESS REQUIRED** with healthy proven members and an unlettered final volume may offer **Review restoring access to verified existing volume**. Use only the reviewed preferred free letter. Keep an already valid alternative letter.
4. **MEMBER MISSING**, **DEGRADED**, **BLOCKED** or **RECOVERY REQUIRED** calls for the slot errors, topology, jobs, history and pending receipts. Record them before changing anything. An explicitly offered partial-continuation review is narrowly bound to the proven prefix and supported job profile. Ambiguous or uncertain attachment intent stays blocked. On Simple, loss of one member can make the whole array unavailable.
5. With four proven detached originals and eligible dirty VHDX logs, **Prepare VHDX log recovery (local copies only)** prepares independent local references and disposable test copies. Original replay has a separate typed authorization. **LOGS RECOVERED** reports that step only. A fresh inspection decides attachment readiness. Disk space, immutable originals/references and all receipt gates matter.
6. **Prepare safe disconnect (read-only; no detach)** assesses readiness only. No executable hot-eject workflow is supplied. Use a separately scheduled human-controlled shutdown for a cold reconnect test. Ordinary recovery never requires the **Review changing layout (erases array)** button. That action discards the old final volume.

For any blocked step, capture its exact status and correlated diagnostics. Preserve stored proof. Do not run a hand-written attach, detach, format or pool-creation command to get past the blocker.
