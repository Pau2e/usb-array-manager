# USB Array Manager

For the maintainer reading order and offline setup, open [START_HERE.md](docs/claude-handoff/START_HERE.md). The [hardware evidence](docs/claude-handoff/HARDWARE_EVIDENCE.md) identifies the generation observed on 18 November 2026.

## Version 0.8.5 — Restart / reconnect recovery

Open **Backend / Deployment → Restart / reconnect recovery** to inspect the
existing deployed array. Read-only discovery proves the original USB hosts,
owned VHDXs and current native attachments, then verifies the same pool, virtual disk,
recorded layout (Mirror or Simple), and final NTFS volume. Changed disk numbers or display letters never choose a target.
Detached original members require a separate reviewed, typed human confirmation.
Recovery never creates or replaces an array, formats, repairs or deletes files.
Interrupted operations remain blocked for human evidence reconciliation.

Start with **Inspect existing array** once. After each confirmed recovery action
finishes or stops, the application checks the current array read-only once and
shows the next applicable review button. It retains the previous outcome above
the new inspection. Each attachment, continuation, log replay and volume-access
change still needs its own review and confirmation. Switching tabs starts no
inspection. If the automatic check fails, retry Inspect explicitly.

If Windows stops the first recovery before the last member because of its exact
suspended mirror job, inspection can offer **Review continuing verified partial
recovery…**. This preserves the verified prefix and requires a new typed
confirmation for the one remaining original member. Unknown jobs, uncertain
attach intents or changed evidence remain blocked. Windows may resume its own
background synchronization; the application issues no repair command.

If every original member is verified and the same healthy NTFS volume has no
drive letter, inspection can offer **Review restoring access to verified existing
volume…**, including when no earlier recovery failed. This requires a separate
`RESTORE ARRAY ACCESS` confirmation. Clean access-only plans bind the successful
deployment and any prior successful recovery, with no pending mutation to close.
Interrupted-recovery plans retain their original receipt reconciliation. It can
restore only the original preferred letter when free; a currently valid different
letter is retained. It never reattaches members, formats, repairs, recreates the
array or takes another volume's letter. Verified final access and an intact new
terminal receipt are required; earlier pending receipts are resolved only by the
historical-recovery path.

If native read-only inspection is blocked by pending VHDX transaction logs after
restart, the recovery page can offer **Prepare VHDX log recovery (local copies
only)…**. It preserves byte-exact reference backups on the PC and tests Windows
log replay on separate disposable copies. Only after all four copy identities
are verified can a distinct `RECOVER ARRAY VHDX LOGS` confirmation authorize
replay on the original files. It does not attach members or recreate storage.
The automatic status check then offers separately reviewed existing-member
attachment. Partial or uncertain replay remains blocked; original files and
recovery evidence are kept.

Read-only commands: `usb-array-diagnostics recovery` and
`usb-array-diagnostics disconnect-plan`. Safe disconnect is **preparation only**:
no live detach/eject command is enabled. The array must remain connected until
a safe hardware procedure is separately reviewed. Reboot/reconnect acceptance
still requires a human-controlled live test; see [the v0.8.5 report](docs/v0.8.5-report.md).

For completed arrays, `backend` and `summary` diagnostics use the same recovery
reconciler and current attachment identities. `backend.recovery` preserves the
actual recovery status; `current_array_proven` is true only for a recovered array
without blockers. Historical deployment evidence remains unchanged.

**New arrays can now select a layout** under **Backend / Deployment → Storage
Spaces deployment**. Mirror remains the default. Changing the selector starts no
operation; review the exact four-member plan and provide its separate typed
confirmation before deployment.

| New-array mode | Data copies | Columns | Provisioning | Planned size with four 26 GiB members |
|---|---:|---:|---|---:|
| Two-way mirror / RAID10-like | 2 | 2 | Fixed | 48 GiB |
| RAID0 / Simple | 1 | 4 | Fixed | 96 GiB |

Simple has no redundancy: losing one member can make the entire array unavailable.
These fresh-plan estimates reserve 2 GiB per member. Windows must still prove
supported capacity and the actual resulting geometry before formatting; an
unsupported request stops without automatic resizing or mode fallback.

This selector applies **only before creating a new array**. An existing array
keeps its recorded layout and its selector stays locked. Historical Mirror plans
using the older capacity estimate remain readable through their original
receipt-backed recovery paths; they are not new deployment choices.

To change an existing array, use **Review changing layout (erases array)…** below
the selector. Choose the other layout and review the exact existing volume,
members and replacement plan. **All files on that array volume will be erased.**
Copy needed files elsewhere, close programs and Explorer windows using the volume,
acknowledge the erasure and type exactly `Confirm` in the separate final dialog.
The reviewed action retains the four production VHDX files and the same pool,
replaces its virtual disk and creates a new empty NTFS volume. The resulting
drive letter may differ; use the final verified result. This does not migrate
files or change layout in place. A busy volume, changed identity or unresolved
history blocks execution. Partial failure preserves evidence and requires human
review; no retry, rollback or pool recreation runs automatically.

If a confirmed layout change stops at its first removal intent but the exact old
array still exists, reopen the idle Administrator GUI and use **Review stopped
layout change (keep old array)…**. This read-only review must prove all original
members and the exact healthy old pool, virtual disk, partition and NTFS volume.
Its separate unchecked acknowledgement and literal `Confirm` authorize updating
PC records only. The failed receipt is retained and bound to a new reconciliation
receipt. No storage command or new layout change follows automatically. After
that completes, request **Review changing layout (erases array)…** separately if
you still want to erase the old volume. Missing, offline, unhealthy or changed
objects, active/unknown jobs and later replacement stages stay blocked.

A Windows desktop application that inventories connected USB storage devices,
maps them to persistent logical slots, and safely benchmarks mounted filesystems.

## Version 0.8.4 — Controlled Storage Spaces deployment

The Storage Spaces deployment tab adds a human-confirmed path from four proven
production VHDXs to a verified two-way mirror and NTFS volume. Review the exact
members and capacity, acknowledge the operation and type its plan-specific phrase.
The service checks actual pool membership and Mirror / 2 copies / 2 columns /
Fixed geometry before formatting. Partial deployment retains durable recovery
evidence and persistent attachments.

Read-only deployment inspection is available through
`py -3.12 -m usb_array_manager.diagnostics deployment`.
See the [v0.8.4 report and manual acceptance plan](docs/v0.8.4-report.md).
Live hardware deployment acceptance is the next human-authorized step.
For an interrupted verified POOL_CREATED stage, use
**Review continuation from verified existing pool…** in the same Windows boot.
Its fresh plan and distinct CONTINUE phrase authorize only the remaining stages.
The original failed receipt stays available and is linked to the successful
continuation receipt. Uncertain later stages require human reconciliation.

Once deployment evidence exists, legacy probes, host preparation and production
file changes stay locked to protect its members. These locks do not indicate an
active worker. Host inventory and saved production creation records remain
visible; live pooled ownership/readiness is checked in the deployment workflow.
Use **Open Storage Spaces deployment** from any backend workflow page.

After the specifically recorded failed mirror-size request, **Review revised
48 GiB mirror plan…** offers a new read-only review and distinct typed confirmation.
It requires the same boot, exact owned files/attachments, the existing four-member
pool with no mirror, no storage jobs and current provider capacity. It never
reattaches missing members or recreates a missing pool. If inspection cannot find
the pool, revision remains locked until separately authorized attachment recovery.

For the recorded pre-mirror failure after a same-boot USB disconnect, **Inspect
deployment state (read-only)** first. If the pool is missing, **Review reattaching
the four original VHDXs…** checks all four files detached, exact file/VHDX/USB
ownership, unchanged history, clear cleanup, no storage jobs and unrelated pools.
A separate typed REATTACH confirmation authorizes persistent attachment only.
The same original pool and four members must then be rediscovered and verified.
Review the 48 GiB mirror plan separately afterward. Mixed/unowned attachments,
reboots, partial earlier recovery and identity ambiguity require further review;
there is no automatic retry, startup attachment, pool recreation or formatting.

If read-only VHDX opening returns Access denied after a power event, the native
adapter records bounded checksum-validated header observations and explains a
nonzero log GUID when present. It never retries with write access: opening for
write can itself replay the VHDX log before attachment. Inspect all four recorded
deployment paths with `py -3.12 -m usb_array_manager.diagnostics vhdx-headers`.
This command reads only the file identifier and redundant headers; it proves
neither ownership, active log contents nor full integrity. A dirty image requires
separate backup/recovery review before the existing attachment flow can proceed.

The missing-pool workflow now offers **Review original VHDX log recovery…**.
It first preserves exact-byte reference backups on C: and tests native recovery
on separate disposable copies of all four sources. These source files stay
read-only throughout review. The confirmation lists source file keys/hashes,
backup paths and native copy identities. An acknowledgement and distinct
`REPLAY VHDX LOGS ...` phrase authorize only Windows log replay on the four
originals. Every source is revalidated and journaled before its writable
information-only open; nothing is attached or formatted. Partial failure keeps
all evidence and blocks retry. After **LOGS RECOVERED**, review reattaching the
original four VHDXs separately, then review the revised 48 GiB plan.
This limited recovery requires the original boot and no attached virtual disks
anywhere on the host. It never detaches another image automatically.

If the original attachment stopped with a fully verified prefix because the
pool appeared before all four sources were attached, use **Review continuing
verified partial reattachment…**. A distinct typed confirmation preserves the
already proven attachments and authorizes only the remaining files. Staging can
show strictly recognized missing-provider records; full verification still needs
four real healthy members. Unknown or ambiguous attachment state remains blocked.
Continuation requires the unchanged old receipt, current native identity and
original boot. A failed continuation requires later human reconciliation.

## Version 0.8.3 — Controlled write foundation

Host preparation and production VHDX workflows retain their typed human
confirmations and now save durable mutation receipts before dispatch. Cleanup
journal blocks apply to host formatting and production prerequisites. Production
verification also binds confirmation to the reviewed manifest digest.

Inspect operation and recovery records with
`py -3.12 -m usb_array_manager.diagnostics operations`. The read-only `summary`
command includes pending operations. Receipts are stored in
`%USERPROFILE%\Documents\USBArrayManager\mutation_operations.json` and correlate
with the existing text and JSONL logs. Pending receipts require manual review.
See the [v0.8.3 development report](docs/v0.8.3-report.md) for the lifecycle,
validation and remaining recovery-interface work.

When every previously recorded production file is missing, open the application
as administrator and run the current-session four-member 8 GiB validation.
In **Production VHDX files**, inspect the files and choose
**Review new production set (keep history)**. Review the four current hosts,
capacity and new paths, then type `START NEW PRODUCTION SET` to authorize creation,
temporary verification attachment and session-owned detach. Cancel remains the
default action. The previous manifest is retained with its digest inside the
new manifest. New filenames use `slotN-<generation>.vhdx` on the proven Volume GUID.
Existing files, changed evidence, collisions or pending mutations block this flow.

## Version 0.8.2 — Runtime diagnostics

Run a diagnostic from PowerShell with Python 3.12:

    py -3.12 -m usb_array_manager.diagnostics summary

An editable or regular installation also provides the equivalent
`usb-array-diagnostics summary` command. Use the module invocation when the
Python Scripts directory is outside PATH.

| Command | Observations |
| --- | --- |
| `inventory` | Current Windows USB inventory and device count |
| `identity` | Saved-to-current slot evidence, matches, conflicts and ambiguous slots |
| `health` | Device and volume health, Windows evidence and host preparation status |
| `cleanup` | Persisted cleanup gate, outcomes by receipt, latest recorded VHDX measurements per slot |
| `backend` | Backend assessments, host readiness, capacity checks, production gate and current production file observations |
| `state` | Validation of the five PC state documents with the application's own readers |
| `summary` | State, cleanup and readiness in one observation |
| `operations` | Durable mutation intent, verified outcomes and pending recovery records |

Each valid command writes one JSON response to stdout. Exit codes are 0 for a
completed observation, 1 for a diagnostic execution error, and 2 for an invalid
command. Inspect `data` for domain outcomes such as `BLOCKED`, `PARTIAL` or
`INVALID`. The envelope includes the session ID, operation ID, application
version, available checkout revision, and paths to the matching log parts.
Use `logs.error` to detect an unavailable log sink.
[Diagnostic JSON schema](docs/diagnostics-v1.schema.json)

The GUI and CLI store rotating UTF-8 text logs and append-only JSONL parts under
`%USERPROFILE%\Documents\USBArrayManager\logs`. Each launch creates a unique
session. Default part size is 10 MiB; complete events stay on one line and old
parts are retained. Filter JSONL by `session_id` and `operation_id`. The
`diagnostic_result` event contains the CLI's data, so its observation can also
be read after the process exits. Nested service spans identify their service in
`details.service`. Probe and four-member validation IDs span GUI authorization,
worker and cleanup recording. Tracebacks accompany exceptions, and returned
probe failures carry their domain status and cleanup outcome.
[Event JSON schema](docs/events-v1.schema.json)

Safety event types include `identity_conflict`, `cleanup_unresolved`,
`write_target_revalidation_failed`, `detach_ownership_failed`,
`production_authorization_blocked`, `state_revision_conflict` and
`unexpected_device_state`. Their IDs describe observations of existing checks.

| Risk class | Execution rule in v0.8.2 |
| --- | --- |
| `READ_ONLY` | The seven diagnostic commands may run automatically. Their output and logs are PC diagnostics. |
| `DISPOSABLE_WRITE` | Existing temporary storage tests use their own confirmed, bounded objects. The diagnostics interface exposes zero write commands. |
| `REAL_STORAGE_MUTATION` | Existing reviewed GUI workflows require human authorization. Diagnostic output never authorizes a mutation. |

The CLI observes each PC document once per command using a read-only snapshot.
Documents can be observed at different instants. A CLI process has its own
session, so distinguish saved validation or a recorded production `READY` from
current file observations and the GUI's in-memory four-member proof. The
`inventory`, `identity`, `health`, `backend` and `summary` commands use a fresh
Windows inventory. Reading `cleanup` and `state` requires only PC metadata.

## Version 0.8.1 — Production VHDX files

**Temporary cleanup fix (2026-11-06):** temporary probes now use the stable
VHDX VirtualDiskId consistently in native and PowerShell checks. Performance
preparation starts only after the original attachment receipt is confirmed,
so a preparation failure retains the evidence needed for exact cleanup.
Recheck remains read-only, shows progress and persistent evidence inline, and
refreshes old results when a different cleanup record becomes blocked.
The known Slot 1 legacy record was recovered at 08:09 Bangkok time on 2026-11-06.
Two original NTFS file-record checks, two empty native loopback enumerations and
consistent inventories of eight physical disks established absence. The cleanup
journal now has 37 resolved records. The initial fix passed 809 tests and the
recovery passed 116 focused tests.

**Background inventory (2026-10-17 fix):** the periodic timer and USB notifications
now collect complete inventory/file observations quietly in the background. Normal
actions stay available during polling and perform their own fresh execution checks.
Identical results, including reordered enumeration, update only **Last inventory
check: HH:mm:ss**. They do not reset models, rebuild pages, change selection/buttons,
start a foreground production inspection, or invalidate any preparation/proof state.
Changed rows update in place; logical-slot selection, workflow tabs and scrolling
are retained. Explicit manual Refresh retains its visible scan behavior.

Material member/volume/filesystem/health changes are reported once and invalidate
the dependent host/probe evidence. Missing/changed production files or unexpected
attachments invalidate production verification without clearing the temporary probe.
Read-only file size/write-time monitoring supplements the existing ownership checks;
it never authorizes ownership or CanPool. Poll results collected during/across an
operation are discarded and recollected afterward. Background monitoring never
attaches, detaches, repairs or modifies production files or their manifest.

Open **Backend / Deployment → Production VHDX files**. This stage creates four
persistent, equal-sized, dynamically expanding raw VHDXs, verifies their exact
identities and simultaneous CanPool eligibility, then detaches them while keeping
the files. Storage Spaces, the mirror, its filesystem and startup attachment remain
future stages. The UI distinguishes **Production prerequisites: READY** from
**Production deployment: PREVIEW ONLY**.

Creation requires four uniquely proven NTFS / Healthy / PREPARED hosts, fresh
volume and free-space evidence, protected-disk exclusions, and successful current-
session post-format four-member temporary validation with cleanup. A saved receipt
alone does not authorize creation after restarting the app. The existing temporary
probe remains exactly **8192 MiB**, expandable, with its original cleanup behavior.

Run as administrator, review all four physical identities, Volume GUIDs, paths,
current free space, retained reserve and recalculated size, then type
**CREATE PRODUCTION VHDXS**. This authorizes file creation and temporary verification
only. Size uses the existing policy: smallest usable host capacity minus
`max(2 GiB, 8%)` reserve and 256 MiB overhead, rounded down to 256 MiB. Approximately
26 GiB is an estimate for the current hosts, never a hard-coded size.

Authoritative paths are `\\?\Volume{GUID}\USBArrayManager\slotN.vhdx`; drive letters
are display-only. All four targets are checked before creation. Any existing target
or manifest blocks a new creation attempt. Files are never overwritten, adopted,
automatically renamed, deleted or recreated. A partial failure stops immediately,
retains successful files and records **INCOMPLETE / NEEDS REVIEW**.

**Explicit resume (v0.8.1 fix):** read-only inspection now reconciles each current
file against its manifest ownership, instead of trusting an interrupted overall
state or stale per-member status. Reports distinguish creation records from
currently proven owned files; older queued progress cannot hide a later creation.
For a genuinely incomplete set, **Resume production VHDX creation** first proves
all hosts, GUIDs, existing file/native identities, missing targets and recalculated
common size. Creation still requires current-session temporary validation and
administrator access. Type **RESUME PRODUCTION VHDXS** after reviewing the exact
preserved and missing slots. Execution rechecks the review and creates only the
never-created absent members, then verifies all four together and detaches them.
Previously owned files that disappear are never recreated. Changed files, foreign
targets, unexpected attachments or a changed manifest/size block resume. A complete
owned set, including an interrupted verification, offers explicit verification
only; no file creation occurs. Resume failure retains every file and requires
another explicit review, with no automatic retry.

The PC manifest is `%USERPROFILE%\Documents\USBArrayManager\production_vhdx.json`.
It records host proof, exact paths, native VHDX UUIDs, file ownership, logical size,
creation results, attached virtual-disk identities, separate verification generation
and per-member detach results. Native file handles protect the exact paths during
operations. Verification excludes physical USB disks and unrelated virtual disks;
all four members must be raw, healthy, exactly sized and simultaneously CanPool=True.
No initialization, partitioning or filesystem creation is performed inside them.

Startup inspection is read-only and never attaches files. A complete saved set is
shown as found with verification stale until an explicit **VERIFY PRODUCTION VHDXS**
action revalidates its ownership and hosts, attaches all four, verifies them together
and detaches them. Missing, changed, foreign or incomplete files require review.
Existing complete-file verification does not reuse a temporary-probe result as
production proof. Created, verified and detached counts are shown separately.

Validation after the background inventory fix: **377 tests passed**, including
simulated Windows/native and GUI workflows. The current live manifest records a
later user-run with 4/4 created, simultaneous CanPool=True and clean detach. A
read-only audit independently confirmed the four current owned files/UUIDs and
detached state. No production create/attach/resume or pool operation was executed
while implementing this fix; resume execution is tested with simulated storage.

## Known-good v0.8.0 baseline — Confirmed USB host preparation

**Post-format reconciliation:** host capacity/free-space checks are shared with
Production Readiness. The current volume must fit its uniquely associated
Get-Disk.Size, with `0 <= free <= volume capacity`; geometry-rounded
Win32_DiskDrive.Size remains unchanged for physical identity. NTFS metadata and
existing files consume space, so free space need not equal either capacity.
Production sizing uses the current volume and independently enforces growth,
overhead and reserve requirements. No old FAT32 capacity or fixed 256 MiB
before/after delta is used to approve the new NTFS filesystem. A failed historical
rediscovery is recovered by **Recheck selected host (read-only)**, recording the
freshly proven NTFS Volume GUID/health/capacity without formatting again.
Production Readiness includes the exact Host Preparation reconciliation decisions;
it cannot omit an unresolved NEEDS REVIEW record just because NTFS is present.

**Host Preparation actions:** a valid click snapshots the selected logical slot
and immediately shows the action in progress. The active action and competing
controls stay disabled until completion. Inventory scans visibly disable host
actions; completion restores eligibility automatically. Duplicate/concurrent
requests display a reason instead of being silently discarded. Mouse/keyboard
selection updates eligibility immediately, and inventory updates preserve selection.
Post-format four-member validation still requires all four hosts PREPARED.

**Raw health diagnostics:** Host Preparation → **Raw health / decision (read-only)**
shows the selected Windows API/property, raw health code/text, operational state,
Win32 volume/logical-disk dirty flags and the final normalized decision. Logs record
only changed diagnostics. This view performs no scan, repair, dirty-bit clearing,
format or preparation, and does not alter the safety gate.

Earlier health audit, before the user's formatting: Slots 1, 2 and 4 reported Get-Volume health Warning
(raw CIM code 1), Full Repair Needed (53263), and both dirty flags true. Slot 3
reports Healthy (0), OK (2), dirty flags false. Direct MSFT_Volume agrees. Warning
is a genuine provider result; unknown/missing health is not invented as Warning.
For destructive format only, a fully observed FAT32 dirty/Full Repair Needed
warning is now classified **FILESYSTEM DIRTY — DESTRUCTIVE FORMAT MAY CONTINUE
WITH EXTRA ACKNOWLEDGEMENT**. It requires Get-Disk Healthy/Online (raw 0/53264),
volume Warning/Full Repair Needed (1/53263), both dirty flags true, a unique mounted
volume association and no provider errors/conflicts. Unknown or different warnings
remain blocked. The volume stays Warning and does not become PREPARED.

The confirmation dialog requires a separate unchecked acknowledgement that the
filesystem may be inconsistent, existing data may be damaged/unrecoverable, and
formatting destroys that filesystem anyway. Backup acknowledgement and the exact
typed phrase are still required. Changed health evidence requires a fresh review.
Final Windows checks enforce physical health, the narrow acknowledged exception,
physical identity and all protected-path exclusions immediately before dispatch.
Healthy NTFS remains mandatory after formatting. No repair or dirty-bit clear runs.

Disk OK
comes from Win32_DiskDrive.Status because the existing physical-disk matcher rejects
slightly different Storage-provider capacities. That selection policy remains
unchanged. These readings alone do not prove hardware/media failure or explain
why the dirty bits were set. No filesystem repair was attempted.

The v0.8.0 physical-identity reconciliation fix supports the actual v0.7.x records
where Storage UniqueId was saved as null. That optional provider field is not
invented or required unconditionally. A complete saved PnP + serial + storage-ID
chain, or a complete saved PnP + serial + USB-parent + valid-container chain,
must uniquely match, with model/capacity corroboration and no conflicting saved
strong evidence. Zero candidates is NO MATCH; multiple candidates or shared strong
anchors is AMBIGUOUS. Both block. Letters, disk numbers and Volume GUIDs never
establish the physical match. Harmless case/padding/GUID-brace differences are
normalized; distinguishing serial/instance-ID characters are retained.

Host Preparation's **Identity reconciliation (read-only)** details show saved
evidence, candidate counts, field comparisons and rejection reasons. Logs update
only when those diagnostics change. **Record proven legacy identity (no USB
changes)** is an explicit metadata-only action after a fresh unique proof. It
preserves the original records, records the proof policy/evidence, and captures a
new Storage UniqueId only if Windows actually supplies one. Diagnostics do not
automatically upgrade records. A physical match alone does not bypass volume
health, system/boot or application/state exclusions. The final Windows backing-
disk check remains mandatory immediately before formatting.

**Permanent diagnostic logs:** GUI and detection CLI sessions automatically write
UTF-8 `.txt` files under `Documents/USBArrayManager/logs`. Logs include timestamp,
process/thread and operation IDs, application lifecycle, GUI events, worker
progress/results, complete diagnostic exceptions/tracebacks, native ownership
evidence, persistence revisions, Windows command/script input and stdout/stderr,
Python/Qt messages and a startup snapshot of saved PC state. No environment
variables are dumped. Logging never runs an additional USB/storage operation.

Each process/session has a unique filename. Files split at approximately 10 MiB
(one complete diagnostic record may exceed this), keeping every old part without
automatic deletion. Each record is flushed; errors and orderly shutdown also
request an OS sync. An optional `_crash.txt` records native fatal traces supported
by Python; it may remain empty during normal operation. Hard power loss or abrupt
termination cannot guarantee a final shutdown record.

**Logs / Details** shows the active path and an **Open log folder** button.
**Clear visible log** clears only the on-screen text, not saved files. If permanent
logging cannot write, the page shows an explicit error; cleanup still follows its
original safety rules. The logger records existing metadata on startup but cannot
reconstruct earlier in-memory messages which were never persisted. Logs contain
local drive identities/paths and are kept on this computer; nothing is uploaded.

**Moving drives between hub ports:** logical slots follow the saved physical
member, not its drive letter, disk number or hub socket. If Windows reports a
different Container ID (as observed when these drives switched from USB 2 to
USB 3), ordinary reconciliation still blocks the unapproved identity change.
Select a drive in Overview and choose **Review drive connections…**. The review
can remember the listed connections only when full USB device ID, PnP ID and
serial uniquely agree, model/capacity agree, and all existing Storage UniqueId
evidence is unchanged. It rejects missing or shared evidence and any other
identity change. Cancel leaves the saved file unchanged.

After confirmation, a fresh read-only inventory must still match the review;
the state revision must also be unchanged. Approved connection profiles are
saved in `slots.json` and survive restart, allowing the same member to move
between ports and return to an approved connection without another approval.
Original reservations, preparation references, production approvals and cleanup
blocks are preserved. This review permits slot recognition only; it does not
renew old host-preparation or production proofs, perform a benchmark, or alter
USB/VHDX files. Those operations retain their own fresh identity checks.

If an already-prepared NTFS host now uses an approved connection but Host
Preparation reports `NO MATCH`, select that member and choose **Review NTFS
host connection (no USB changes)…**. Review its serial, original/current
Container ID and unchanged NTFS Volume GUID, then type `RECHECK SLOT n` for the
selected slot. A fresh inventory and Windows volume-to-physical-device query
must prove the same host after confirmation. Missing/conflicting/shared evidence,
changed volume or stale saved-state revisions reject the operation.

This records a separate connection authorization in `host_preparation.json`;
original slot evidence and the previous host observation remain preserved.
It applies to NTFS rechecks only and never grants FAT32 formatting consent.
Ordinary refresh does not create this authorization. The saved profile and its
identity must still be valid whenever it is used. The operation invalidates old
four-member validation, preserves cleanup blocks, and leaves production manifests
unchanged. Existing production files may still require separate identity review.
The top prerequisites label now follows the production readiness checks,
including Host Preparation; backend capability `SUPPORTED` alone is not `READY`.

Read-only audit on 2026-10-16 found a unique physical proof for all four saved
members. Under the revised destructive-format policy, Slots 1, 2 and 4 qualify
only for the extra-acknowledgement review; Slot 3 is READY FOR PREPARATION.
That earlier audit recorded FAT32, 0/4 PREPARED; it predates the user's formatting.
The policy does not suppress or repair warnings.
The user's saved slots and USB filesystems were left unchanged by the audit.

Open **Backend / Deployment → Host Preparation** to inspect all four assigned
members, their complete physical/volume identities, health and preparation state.
This version can **erase one explicitly confirmed FAT32 USB host volume and
format it to NTFS**. Run the application as administrator for that operation.

Select one member, review its identity and destructive warning, acknowledge
**“I have backed up or intentionally do not need the data on this USB member”**,
then type its exact phrase, such as **FORMAT SLOT 1**. The checkbox starts
unchecked. Backup is acknowledged, not verified; this version does not copy or
restore data. Keep backups independently and restore needed files yourself before
relying on a production capacity estimate. No Format All or automatic next member
exists. Cancel leaves the member untouched.

Preparation reuses the existing CIM/StorageDevice/HostVolume inventory and saved
slot identity. Assignment-time evidence survives ordinary slot reconciliation.
It rejects weak/conflicting/duplicate identities, unexpected capacity, non-USB or
non-removable media, unknown health/protection, and system/boot/application/state
disks. A final Windows-side inventory and partition/volume association check must
still match the confirmed target. Formatting receives an exact verified volume
CIM object, never a blindly selected drive letter or disk number. The Storage
provider must work for this destructive operation; provider failure blocks it.

After Windows confirms formatting, the worker queries the same physical member
again, discards the old GUID as authority, verifies one healthy NTFS host, and
records the freshly observed GUID, capacity and free space. A changed letter is
acceptable. Formatting/rediscovery failures stop that member; they never retry
format or advance to another member. Use **Recheck selected host (read-only)**
after manually reviewing a failed/interrupted operation, or to revalidate an
existing NTFS member. Recheck records current identity; it performs no storage
mutation and does not verify restored user files.

Per-slot stages and logs persist in `Documents\USBArrayManager\host_preparation.json`.
An interrupted stage appears as NEEDS REVIEW. Current inventory must still match
persisted PREPARED evidence after restart. A background worker and shared UI busy
boundary serialize preparation with benchmarks/probes. Closing waits for the
worker; a separate Windows helper lock blocks another preparation/recheck while a
surviving format process remains active. There is no forced format cancellation.

The page reports 0/4 through 4/4 PREPARED. When all four current hosts are verified
NTFS, it displays **POST-FORMAT PRODUCTION ESTIMATE** using fresh capacities/free
space and the existing conservative reserve/overhead/256 MiB rounding policy.
Refreshing after restoring files rechecks free-space readiness. It never assumes
26 GiB or that existing data can be reclaimed.

Preparation invalidates prior four-member proof. Run the existing **four-member
8 GiB validation** again after all hosts are prepared. Its timestamp, preparation
generation and new host evidence are recorded for audit; current capability proof
remains session-only and cannot be restored from the JSON file after restart.
Host/layout changes invalidate proof again, including a change later reverted.

**Production VHDX creation, Storage Spaces pool/mirror creation, final filesystem
creation and startup auto-attach remain NOT IMPLEMENTED.** Their command views
remain PREVIEW ONLY. The temporary 8192 MiB dynamic capability probes, CanPool
matching, VHDX lifecycle/cleanup and sequential benchmark paths are unchanged.

Validation uses simulated formatting and fake storage objects, including real
Windows PowerShell parsing and synthetic dispatch guards. No physical USB format
or live VHDX hardware test was performed during implementation. Live preparation
and post-format hardware acceptance remain to be verified by a deliberate user
workflow; the tests do not establish live hardware success.

## Historical release 0.7.5.3 — Conservative sizing and separate inventory/benchmark tabs

Production VHDX sizing uses the smallest usable host volume. Reserve
**max(2 GiB, 8% of that capacity)** as host filesystem working space, add
**256 MiB** of VHDX/filesystem overhead, and round the remaining logical size
DOWN to 256 MiB. The same calculated size is used on all four members. For
approximately 28.64 GiB hosts this gives about 26.00 GiB each, 104 GiB raw
virtual capacity and 52 GiB theoretical two-way mirrored capacity; formatted
capacity is estimated slightly lower, never promised exactly.

This remains a pre-format estimate for FAT32 hosts. Migration requires fresh
Volume GUID discovery, capacity/free-space and existing-data checks, recalculated
reserves/sizes and current validation before any future creation. Command previews
retain `<RECALCULATED_VHDX_SIZE_MIB>` while migration is outstanding.

**Overview** and **Benchmarks** are separate full-width tabs again. The original
widgets, inventory/benchmark models, slot state, controller signals and sequential
batch services are reused, not cloned. Changing tabs does not reload or copy
benchmark results or slot state. The unused merged-page wrapper was removed.
Current runtime, project and installed package metadata report **0.7.5.3**.
Existing preview/readiness, GUID identity, probing, cleanup, safety and RAID/Storage
Spaces layout behavior remain intact. No production action or Version 0.8 work
has been added.

Manual checks: verify the sizing calculation and pre-format placeholders; switch
between Overview and Benchmarks after a result, verify slots/results remain the
same, and check slot assignment, per-slot benchmark actions, Runs and Benchmark All.

## Historical release 0.7.5.2 — Preview/readiness cleanup

Final UI cleanup merges inventory and benchmark controls into one
**Overview / Benchmarks** page. The original inventory panel sits on the left
and the original benchmark panel on the right, in a resizable 45% / 55%
horizontal split. Both retain their existing models, selection, signals and
services; no independent second benchmark UI exists. Per-slot benchmark buttons
are placed beside the slot column visually, keeping actions visible in the
narrower panel without changing model indices. Wider tables scroll horizontally.
The standalone Benchmarks navigation tab is removed. Runs, Benchmark All,
qualification/status/help, slot assignment and refresh remain unchanged.

That release's source, project/package metadata and installed editable distribution
reported **0.7.5.2**. Earlier version headings below describe historical changes,
not the current running application.

Deployment preview and Production readiness now use the same production planning
text. Each member displays its current letter for readability, its authoritative
persistent Volume GUID, and the deterministic `USBArrayManager\slotN.vhdx` path.
Unknown host identity never falls back to a drive-letter-based production path.

Blocked plans still show the complete future sequence and conditional command
templates, labelled **PREVIEW ONLY — BLOCKED — DO NOT EXECUTE**. This does not
remove any blocker or add an executor. After FAT32 → NTFS migration, rediscover
and revalidate every Volume GUID, restore user data, remeasure capacity/free space,
recalculate reserves/VHDX size and repeat four-member validation before production
creation. Current sizing is a **pre-format estimate**, not an approved final size.
Migration command templates use post-format GUID and size placeholders, never
blindly carrying old values forward.

Manual checks: after four-member success on FAT32, open Deployment preview and
confirm the blocked banner, four GUID/path mappings, all future steps and sizing
placeholders. Compare it with Production readiness's command preview. No production
files, formatting, pools or startup registrations should be created.

## Historical release 0.7.5.1 — UI/state summary cleanup

The backend capability label is shown once. Production status wording is derived
from active filesystem and saved-plan blocker categories, without changing the
underlying blockers or validation rules. Planned operations headings use
`Planned operations by drive — Slot N` with explicit paragraph separation.

The user also approved a narrow temporary-performance-volume preparation fix:
the verified temporary VHDX partition is formatted before assigning its test
drive letter, preventing exposure of an unformatted drive to Explorer. This
avoids the Windows "You need to format the disk" prompt caused by early letter
assignment. It does not change physical USB letters, modify physical partitions,
alter capability-only probing/CanPool queries, or bypass identity verification.
Format errors still stop preparation and use the existing detach/delete cleanup.
No global automount, Windows notification or registry settings are modified.

Manual checks: verify the concise top summary for FAT32-only and combined
blockers; check each slot heading; run a confirmed performance test and verify
that Windows no longer prompts to format the temporary drive and cleanup succeeds.
Do not click Format in a Windows prompt; cancel and inspect Logs / Details if one
still appears. No production deployment or Version 0.8 work is included.

## Version 0.7.5 — Production readiness (PREVIEW ONLY)

Backend / Deployment includes a Production readiness tab with checklist, host
filesystem facts, deterministic Volume GUID file paths, sizing/capacity estimates,
future command text and reboot/auto-attach planning. A proven backend is SUPPORTED
even when production deployment is BLOCKED by FAT32. NTFS is recommended for this
Windows-only plan; filesystem migration is never performed automatically.

The equal dynamic VHDX logical size is derived from the smallest usable host
volume, now reserving max(2 GiB, 8%) per host plus 256 MiB for VHDX/filesystem overhead, rounded
down to 256 MiB. Each host must have enough current free space for full growth
and the reserve; existing files are not assumed reclaimable. Capacity previews
use two-way mirroring, a 1% pool allocation margin and then a 1% NTFS allowance.
These are estimates, not provider allocation guarantees.

The planned Storage Spaces geometry is **two-way mirror / RAID10-like**, four
members, two data copies and two columns. This does not enforce the RAID planner's
fixed mirror pairs or guarantee survival of two member failures. Future deployment
must confirm that Windows honors the requested geometry, without silent fallback.
The final mount point is unconfigured and reported as WARNING when other checks
are ready.

Layout parameter reference: [Microsoft New-VirtualDisk documentation](https://learn.microsoft.com/en-us/powershell/module/storage/new-virtualdisk).

Production eligibility reuses clean four-member simultaneous validation and binds
it to the saved plan, physical slot identities, host Volume GUIDs, filesystem and
capacity snapshot. Letter changes alone are harmless. Filesystem migration,
changed volume identities or saved plans require fresh validation. Results are
session-only, not inferred from a saved plan after restart. Missing or ambiguous
volume mappings block planning; only read-only Win32_Volume inspection was added.

All production steps are **PREVIEW ONLY — NOT EXECUTED**. There is no deployment
executor, enabled Deploy/Create button, production file creation, physical disk
formatting, pool creation, drive-letter assignment or startup registration.
Existing temporary capability/benchmark controls retain their own confirmations
and cleanup behavior.

Manual regression checks:

- With a saved plan, run the existing four-member validation: backend SUPPORTED,
  four-member checklist READY, FAT32 host filesystem BLOCKED; no extra single probe.
- Check all four host identities, filesystem/free-space values and deterministic
  `slot1.vhdx` through `slot4.vhdx` paths; no production files should exist.
- Review the size derivation, capacity chain, commands and startup notes.
- Unplug a member or change the saved plan: production validation must be BLOCKED.
- Restart: validation must require current session proof.
- At 1280×720 / 1366×768, verify the new local tabs/details remain accessible and
  all existing single-slot and sequential batch controls still work.

## Version 0.1 features

- Detect connected USB storage devices
- Display model, serial number, capacity, drive letters, and physical device path
- Display USB vendor ID and product ID when Windows exposes them
- Refresh automatically and on demand
- Keep device discovery off the GUI thread
- Perform inventory queries only; no disk-changing operations are implemented

## Version 0.2 progress

- Display BusType, MediaType, CanPool, and HealthStatus when Windows exposes them
- Detect USB storage insertion and removal through Windows device-change events
- Keep a slow reconciliation scan as a fallback for missed notifications
- Assign persistent logical slots 1–4 using layered Windows device identity
- Reserve assigned slots while their devices are disconnected
- Store slot mappings in `Documents\USBArrayManager\slots.json`
- Migrate existing AppData slot mappings automatically without deleting the old copy
- RAID, formatting, partitioning, and raw-disk operations remain out of scope

## Version 0.3 features

- Benchmark one connected, assigned slot at a time
- Measure sequential read, sequential write, initial burst write, and sustained write
- Offer an optional lightweight random 4K test
- Show progress and allow safe cancellation
- Store the latest result for each slot in
  `Documents\USBArrayManager\benchmark_results.json`
- Qualify results as `GOOD`, `SLOW WRITE`, `SLOW READ`, `UNSTABLE`, or
  `NOT TESTED`

The benchmark creates a unique 1 GiB temporary file on the mounted filesystem.
It never opens or overwrites a raw disk. The file is opened with Windows
unbuffered I/O, writes use write-through I/O, and the temporary file is deleted
after success, failure, or cancellation. At least 1.5 GiB must be free so that
512 MiB remains unused.

The first 64 MiB is reported as burst write speed. Sustained speed is measured
over the remainder of the file, after a flash drive's fast write cache may have
started to fill. The USB device's own controller cache can still influence the
results, so these numbers are intended for comparing and qualifying the array's
USB drives, not as laboratory-grade hardware measurements.

Version 0.3.1 opens the temporary test file with Windows unbuffered I/O so
sequential and random reads are measured from the USB device instead of the
Windows file cache. Write tests use write-through I/O. Results produced by the
older cached method are ignored and shown as `NOT TESTED` until rerun.

## Version 0.4 features

- Build a completely read-only RAID10 simulation from connected logical slots
- Select an even number of drives and manually define each mirror pair
- Suggest pairings that favor similar capacities and sustained write speeds
- Estimate pair and complete-array capacity, efficiency, write, conservative
  read, and theoretical maximum read performance
- Identify pair bottlenecks and warn about capacity mismatch, write-speed
  mismatch, slow drives, missing benchmarks, and disconnected slots
- Explain the performance assumptions and label every throughput value as an
  estimate rather than guaranteed RAID performance

For a mirror pair, usable capacity and sustained write use the slower or smaller
member. Conservative read uses the slower member, while theoretical maximum read
adds both members. Complete-array throughput adds the estimates of the striped
mirror pairs. Real performance may be lower because the model does not include
shared USB hub bandwidth, USB topology, controller overhead, filesystem,
workload, or the behavior of a future RAID implementation.

The planner never creates an array and never writes to a drive.

Version 0.4.1 validates every possible mirror-pair layout for four selected
drives. Suggestions maximize the sum of each pair's slower sustained write
speed. When write estimates are tied or within 5%, lower capacity waste is used
as the secondary decision. If benchmark data is missing, the planner does not
guess throughput and falls back to minimizing capacity waste. The GUI shows the
number of layouts evaluated and explains why its suggestion was selected.

Version 0.4.2 adds a read-only failure and degraded-mode simulator to the current
mirror pairing. Any selected slot can be marked as simulated failed. Each pair is
shown as `HEALTHY`, `DEGRADED`, or `FAILED`; the complete array remains available
only while every mirror pair has at least one working member. Degraded read
estimates use the surviving member's benchmark result. The simulator lists
working drives, lost redundancy, at-risk pairs, and whether another failure can
be tolerated. Simulation never changes a disk or creates a RAID array.

## Version 0.5 features

- Save one RAID10 mirror layout by persistent logical slot number in
  `Documents\USBArrayManager\raid10_plan.json`
- Reload the saved plan when the application starts and reconcile it with current
  slot reservations instead of drive letters or physical-disk numbers
- Report `READY`, `WARNING`, or `NOT READY` with explicit preflight reasons
- Treat missing mappings, disconnected or ambiguous members, unhealthy Windows
  status, missing benchmarks, and unstable members as not ready
- Warn about benchmarks older than 30 days, capacity mismatch, slow members, and
  unavailable health or capacity information
- Export a plain-text, read-only plan and readiness summary for documentation
- Preserve the existing rule that a slot reassignment removes that slot's saved
  benchmark, making the plan not ready until the new member is tested

The saved plan is only a logical-slot planning record. Saving, validating, or
exporting it never issues disk-management commands and never writes to USB media.

## Version 0.5.1 UI organization

- Reorganizes the application into Overview, Benchmarks, RAID10 Planner, Failure
  Simulator, and Logs / Details tabs
- Keeps hardware inventory and qualification concise on the Overview tab
- Moves benchmark results, timestamps, progress, cancellation, and controls into
  a dedicated Benchmarks tab without changing benchmark safety behavior
- Separates planning and failure simulation visually while retaining one shared
  RAID estimate and simulated-failure state
- Records meaningful hot-plug, reconciliation, slot, benchmark, saved-plan, and
  validation events without logging unchanged periodic scans

Version 0.5.1 changes GUI organization only. Storage discovery, slot identity,
benchmarking, RAID calculations, optimization, failure rules, persistence,
readiness validation, and all disk behavior are unchanged.

## Version 0.5.2 UI polish

- Displays saved benchmark timestamps in readable local time with the local
  timezone instead of raw ISO strings
- Shortens long identity values in the Overview table while preserving complete
  serial, storage, container, USB, and PnP identity details in the tooltip
- Makes RAID10 drive selection and pairing controls more compact and removes
  unnecessary vertical expansion
- Verifies the populated interface at 1280×720 and 1366×768 while preserving the
  shared Planner/Failure Simulator state

Version 0.5.2 is presentation-only. It does not change device discovery, slot
identity, benchmarking, RAID calculations, optimization, failure simulation,
plan persistence, readiness validation, or disk behavior.

## Version 0.5.3 UI bugfixes

- Displays the local benchmark timestamp as `YYYY-MM-DD HH:MM` without the long
  Windows timezone name; persisted ISO timestamps remain unchanged
- Keeps Failure Simulator columns stable after checkbox changes, repeated resets,
  tab switches, and planner-state refreshes
- Sizes compact failure columns to their contents and stretches the read-estimate
  column across the remaining table width using persistent Qt header policies

Version 0.5.3 changes UI rendering only. RAID calculations, benchmark execution,
failure rules, persistence, readiness validation, and disk behavior are unchanged.

## Version 0.6 backend capability and dry-run planning

- Adds a GUI-independent RAID backend interface with a read-only Windows Storage
  Spaces capability implementation
- Probes Windows disk number, removable/fixed state, BusType, MediaType,
  CanPool, partitions, filesystems, health, operational status, and boot/system
  protection fields
- Adds a Backend / Deployment tab with `SUPPORTED`, `PARTIALLY SUPPORTED`,
  `UNSUPPORTED`, or `UNKNOWN` status and explicit requirements or blockers
- Reconciles every dry-run member through the saved logical-slot plan and shows
  its current physical disk, identity, model, capacity, and future operations
- Rejects system/boot disks, duplicate physical identities, disconnected or
  ambiguous members, and saved-plan mapping mismatches
- Shows a PowerShell command outline only as text under the permanent label
  `PREVIEW ONLY — NOT EXECUTED`

Version 0.6 has no RAID execution method and no Create RAID button. Its additional
Windows queries use only read-only inventory commands. It never initializes,
clears, partitions, formats, pools, mounts, unmounts, or otherwise modifies a disk.

## Version 0.7.2 VHDX-backed Storage Spaces evaluation

- Adds `VHDX-backed Storage Spaces` through the existing `RaidBackend` interface
- Lets the user select one mounted logical USB slot for an explicit temporary probe
- Creates a uniquely named dynamic VHDX only inside
  `.usb-array-manager-vhdx-test` on that selected filesystem, with a logical
  size of 8 GiB for every filesystem, including FAT32; the capability-only
  probe does not allocate or fill the complete 8 GiB
- Attaches the temporary VHDX and reports its virtual disk identity, BusType,
  size, MediaType, CanPool, rejection reason, operational status, and health
- Always attempts detach and deletion; cleanup failures prominently report the
  exact leftover path and never continue silently
- Optionally compares direct-filesystem and VHDX-filesystem sequential read,
  sequential write, and sustained write using temporary benchmark files
- Initializes and formats only the disposable virtual disk inside the temporary
  VHDX for that optional performance test; the physical USB disk is never passed
  to initialization, partitioning, formatting, or Storage Spaces creation commands
- Blocks production planning on FAT32 because files larger than 4 GiB cannot be
  stored there, without offering or performing filesystem conversion
- Produces a four-slot mapping and future Storage Spaces requirements as
  `PREVIEW ONLY — NOT EXECUTED`; no production VHDX or real pool is created

The temporary VHDX lifecycle uses built-in Windows DiskPart, so the Hyper-V
PowerShell module is not required. PowerShell Storage cmdlets are used only to
inspect and verify the newly attached file-backed disk. Missing DiskPart,
insufficient free space, non-poolable virtual disks, and any attach, detach, or
cleanup failure are reported without modifying existing USB data.

DiskPart is invoked only with explicit temporary `/s` script files. Create and
attach share one script, detach uses a separate cleanup script, every script ends
with `exit`, and each temporary script is deleted immediately after its process
finishes. The generated commands and captured exit code/stdout/stderr are retained
in Logs / Details.

Before creating a VHDX, the probe takes a read-only disk snapshot. If the modern
Windows Storage provider itself fails (for example, `Get-Disk` returns CIM
`Invalid property`), the probe records the fully decoded provider diagnostic and
falls back to `Win32_DiskDrive` for safe before/after disk-number detection. In
that case it independently tries `Get-PhysicalDisk`, the primordial storage-pool
pipeline, and direct `MSFT_PhysicalDisk` CIM. A provider object is accepted only
when its identifiers and virtual-disk attributes safely match the verified new
disk. If none can expose a match, `CanPool` remains unknown rather than being
guessed, and the main UI directs the user to Logs / Details.

Every attached VHDX is independently correlated with a file-backed physical-disk
record before accepting `CanPool`; a disk number alone cannot override a
conflicting Storage UniqueId or bus type. Logs include each candidate's identity,
size, `CannotPoolReason`, and `OtherCannotPoolReasonDescription`. A negative
undersized or capacity-constrained probe is reported as inconclusive (`UNKNOWN`)
while preserving Windows' actual `CanPool=False` value. Other rejections apply
to the tested configuration and do not establish universal VHDX incompatibility.

On the investigated Windows 10 22H2 machine, a temporary 512 MiB expandable VHDX
on NTFS reported `Insufficient Capacity`, while an 8 GiB expandable VHDX reported
`CanPool=True`. Both were verified, detached, and deleted. This confirms
eligibility for that configuration; it does not validate a four-USB production
array or measure its performance.

DiskPart VHDX operations require the application to be started as Administrator.
The elevation preflight runs before creating the test folder or VHDX. A
non-elevated session reports `NEEDS ADMINISTRATOR`, and VHDX performance testing
stays disabled until that slot and physical-device identity complete a successful
capability probe.

Qualification defaults:

- `UNSTABLE`: write-sample coefficient of variation is at least 0.50
- `SLOW WRITE`: sustained write is below 20 MB/s
- `SLOW READ`: sequential read is below 50 MB/s
- `GOOD`: none of the conditions above apply

## Version 0.7.3 batch controls and averaged results

- Benchmarks: choose 1, 3, or 5 runs and use **Benchmark All** for every connected
  assigned slot. A confirmation lists the targets and repetitions; every run
  repeats the existing mounted-filesystem preflight and temporary-file cleanup.
- Backend / Deployment: **Probe All 4** checks the saved RAID members (or slots
  1–4 before a plan is saved). **Run Performance Test All** requires a successful
  capability probe for every current member and supports 1, 3, or 5 runs.
- All jobs run sequentially. A worker must finish its complete cleanup before
  another slot or run starts. Conflicting single-slot and batch controls are
  disabled while a storage job is active.
- Benchmark means become the current saved result; the table shows the run count.
  Optional `run_count` and `individual_runs` fields preserve the existing JSON
  schema and measurement method. Older unbuffered results load as one run; older
  cached results remain ignored as before. Qualification uses the existing rule
  on averaged read, sustained write, and write-stability measurements.
- A compact performance table shows mean direct/VHDX read, write, sustained-write
  speeds, and the arithmetic mean of each run's overhead percentage. VHDX results
  remain in the current session, with every individual run in Logs / Details.
- A failed slot is reported and remaining slots continue when cleanup succeeds.
  Incomplete slots retain their previous benchmark; partial repetitions are logged
  but never saved as a complete requested-run average. Cleanup failures stop the
  batch. Cancel and window close finish the current batch run and cleanup first.
- Backend / Deployment uses a horizontal workspace: probe controls/details on
  the left; batch results and tabbed requirements, disk mapping, and preview on
  the right. Direct, VHDX, and overhead columns share available table space.
  Splitters resize each area; only individual detail views scroll when needed.
  Physical-disk operations,
  benchmark measurement formulas, eligibility, RAID planning, and dry-run behavior
  keep their existing implementation.

## Version 0.7.4 simultaneous four-member capability validation

Use **Validate 4 VHDXs Together** in Backend / Deployment to test all four
assigned RAID members as one temporary attachment set. After confirming the
listed members, the application preflights all four identities, mounted writable
filesystems, free space, and system/boot-disk exclusions before creating files.
It creates one unique 8 GiB expandable VHDX per member inside a separate
invocation-owned directory under `.usb-array-manager-vhdx-test`.

Creation and attachment commands still run one at a time. All four VHDXs then
remain attached during a shared Storage Spaces capability snapshot. Existing
DiskPart creation/attachment, inventory fallback, and Storage Spaces matching
helpers are reused. Read-only `Get-DiskImage` links each exact file path to its attached disk;
file-backed type, virtual size, disk identity, UniqueId, DeviceId/ObjectId and
virtual model are checked where exposed. All four image links are checked again
after the capability queries. Ambiguous or duplicate mappings are rejected.
Shared JSON arrays are explicitly enumerated for Windows PowerShell 5.1 so
physical disks remain separate records. Malformed serialization is diagnosed as
a provider-query failure; it cannot masquerade as one successful disk record.

The **Four-member validation** result tab shows Slot, VHDX, Disk, Identity
verified, CanPool, CannotPoolReason and Status. Hover a row for the full path,
identity fields, failure reason and cleanup status. Overall **READY** requires
all four members verified and `CanPool=True` during the shared attachment window,
followed by successful cleanup. A negative, missing or ambiguous result reports
PARTIAL/FAILED and a per-slot reason. Production deployment remains a separate
assessment: FAT32 does not alone block this small expandable temporary test, but
still blocks production VHDXs larger than its single-file limit.

A `finally` cleanup handles each member independently, even after another member
fails. Each file uses `OwnedTemporaryFile` identity proof. After attachment, the
same file stays pinned while `ProbeAttachment` retains and proves its native
virtual-disk handle. Cleanup revalidates that exact attachment, detaches through
the retained handle, verifies detachment, closes the handle, then deletes only
the proven original file by handle. There is no pathname-only detach fallback.
Missing ownership or a replaced/renamed file preserves the artifact and fails
closed; partial attachment without a confirmed receipt is never detached.

Before the worker starts, all four RUNNING records are saved atomically under
`probe_cleanup` in `host_preparation.json`. File and attachment identities are
checkpointed independently for each member. Completion is saved before READY can
be published. Unproven cleanup, interrupted work or a failed metadata write blocks
further probes and production readiness across restart. Ordinary refresh cannot
clear the block. **Recheck cleanup** performs read-only identity reconciliation;
it does not detach or delete anything. Path disappearance alone is insufficient.
Window close requests a stop between stages and waits for cleanup.

Artifacts left by an older version without these durable receipts are not
automatically adopted or removed. They require separate identity-proven recovery
before testing again; installing this fix or restarting does not clean them up.

This capability test creates no pool, partitions, filesystem or production VHDX,
and performs no benchmarks. Existing Benchmark All, Probe All 4, and Performance
Test All remain sequential. Full diagnostics and cleanup outcomes appear in
Logs / Details.

## Version 0.7.4.1 validation-state bugfix

A successful four-member validation now satisfies the deployment-planning probe
prerequisite without a separate single-slot probe. The backend retains the latest
four-member result in the current session, tied to the physical identities used
by that test. All four identities must remain current and unambiguous, all four
members must have `CanPool=True`, and cleanup must have succeeded.

A later failed validation replaces that evidence, and unexpected worker failure
clears it. A valid independent single-slot probe still satisfies the prerequisite
as before. No capability proof is persisted to disk; restarting the app does not
inherit proof from the previous session or a reloaded RAID10 plan. FAT32 production
blockers, lifecycle/CanPool checks, calculations and text-only deployment behavior
remain unchanged.

## Requirements

- Windows 10 or later
- Python 3.12
- Windows PowerShell

## Installation

```powershell
py -3.12 -m pip install -e .
```

## Run the GUI

```powershell
py -3.12 -m usb_array_manager.app
```

The original console detector is also available:

```powershell
py -3.12 -m usb_array_manager
```

## Run the tests

```powershell
py -3.12 -m unittest discover -s tests -v
```

## Safety

Inventory and slot detection are read-only. Version 0.3 writes only a temporary
benchmark file after explicit confirmation. It does not format, partition,
initialize, mount, unmount, erase, or access raw physical storage devices. Version
0.7.5 production planning only inspects, calculates and displays text. Existing
optional VHDX performance tests may initialize and format only a newly created
disposable virtual disk inside its uniquely named temporary VHDX, after explicit confirmation.
The simultaneous four-member capability test never initializes or formats even
its temporary VHDXs.
