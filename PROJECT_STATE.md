# USB Array Manager — Project history

**Read checkpoints by date.** The 18 November handoff inspection recorded a 96 GiB Simple stripe and a CLEAR journal with 28 receipts and zero pending operations. The earlier initial removal intent below was subsequently reconciled. For the observed IDs, timestamps and supporting receipts, see [Hardware evidence](docs/claude-handoff/HARDWARE_EVIDENCE.md). Run the read-only diagnostics before making a decision about the live array.

**Latest recorded checkpoint — 25 November 2026.** A human-approved reattachment and separate access restoration succeeded on 24 November (receipts `95896aa134a34106b5af1133db1f8ef5` and `d4500f3e265e45929da556d408dc65dc`). A read-only inspection on 25 November then found all four original VHDXs detached again, the journal CLEAR with 43 receipts and zero pending, and the status READY TO REATTACH; the reason for the detachment was not established. The recovery fix is commit `36877ec` on `development/v0.8.5`. The active checkout is `H:\UsbArray\USB_Array_Manager`.

## Current version

**v0.8.5 — restart / reconnect recovery**

### Historical checkpoint — 2026-11-18, before live reconciliation

The next human-confirmed layout change passed review but stopped during locked
volume preparation with `Ambiguous or absent: partition volume`. Lock/dismount
can hide the old Get-Volume row. The locked guard now accepts an absent row only
while holding the exact native Volume GUID lock, with all original pool/member,
Spaces disk and partition proofs retained. Normal pre-lock inspection still
requires the original healthy NTFS volume; a conflicting visible row blocks.

That failed attempt created a real pending initial removal intent. Do not reset
the state or rerun removal automatically. A separate **Review stopped layout
change (keep old array)…** workflow proves the entire exact healthy old array,
then requires an unchecked PC-only acknowledgement and literal `Confirm` before
restoring the original deployment object in PC records. The original failed
receipt stays byte-for-byte intact; a new strictly validated receipt resolves it.
There are no native storage writes in this reconciliation. Erasure needs another
separate layout review and confirmation. Later, offline, missing, unhealthy,
ambiguous or busy states remain blocked; failure/interruption remains pending.

Read-only metadata validation of the real record finds 26 operations and one
pending initial REMOVE intent, with unchanged top-level PC JSON. The development
process is not elevated; the Administrator GUI must freshly prove the old live
array before offering its PC-only final confirmation. Earlier CLEAR/25-operation
checkpoints below describe the state before the human's failed confirmed attempt.
Validation results for this patch are recorded in docs/v0.8.5-report.md.
All 1411 distinct tests from all 106 test modules passed in six isolated Windows
processes (298/198/275/241/163/236); all six exited successfully. Focused native,
service, GUI and receipt checks, critical Ruff, compilation and whitespace checks
also passed. Real Administrator storage acceptance remains a separate GUI test.

A second human review exposed a pooled-provider assumption: Get-DiskImage |
Get-Disk cannot resolve an underlying member that the pool exposes only as
PhysicalDisk. The mode-change boundary now reuses the existing pooled-safe
prove_images check and the existing native VHDX reader for file identity, stable
image ID, size and current physical path. PowerShell corroborates that mapping
with Get-DiskImage and the uniquely proven PhysicalDisk, while retaining the
final Spaces disk/partition/NTFS and protected-host checks. Member numbers never
select the target. All 119 focused regression methods passed, including a pooled
member mock that always rejects MSFT_Disk lookup. Details are in the report; no
production attach, detach, offlining, removal or formatting ran during this fix.

The first human mode-change review exposed an encoding compatibility defect:
the original native IO_VERIFIED stage stores its SHA-256 as Base64, while the new
native boundary accepted only hexadecimal. The boundary now accepts canonical
Base64 decoding to exactly 32 bytes and the existing 64-character hexadecimal
form, preserving the recorded text and receipt hashes. Invalid lengths, types,
characters, whitespace, padding and noncanonical padding bits remain blocked
before native dispatch. The same real persisted record now passes this parser
read-only; the PC journal remains CLEAR, 25 operations, zero pending, with
unchanged JSON files. All 85 focused native/receipt/access/service/GUI regressions
passed, as did critical Ruff, compilation and whitespace checks. Details are in
docs/v0.8.5-report.md; the full-suite result below predates this narrow fix.

The user expanded the approved scope to a separately confirmed layout change for
an existing completed array. The original selector remains locked; a new
**Review changing layout (erases array)…** button opens a target choice, exact
read-only review and a final unchecked backup/erase acknowledgement plus literal
`Confirm`. This authorizes erasing the listed old virtual disk/NTFS volume and
creating the new empty layout in the same proven pool, retaining all four owned
production VHDX files. It does not preserve or migrate files from the old volume.

Current physical/VHDX/native/pool/volume identities, trusted receipts and quiet
storage jobs must be revalidated. A busy volume must block safe removal. Partial
failure retains durable stage/identity evidence and requires manual review; no
automatic retry, rollback, pool recreation or uncertain recovery resume is added.
Confirmed success or failure receives one automatic read-only recovery check;
cancelled reviews and tab switching dispatch no mutation or repeated inspection.

The extension adds 64 distinct methods: 16 service, 13 native, 14 receipt and
21 UI methods. Focused checks passed, including worker routing, both mode-change
directions, interrupted stages, stale generation/state, final receipt failure and
read-only permanent-log/diagnostic evidence. All 1379 distinct full-suite methods
passed in three isolated groups (557/442/380). Critical Ruff, compilation and
whitespace checks passed.
The preceding 1315-method result below belongs to the earlier new-array feature.
No real array mode change, production VHDX source write, detach or reboot is
performed during development. Live acceptance must be separately human-approved
after external backup of anything needed from the target volume.

The real PC journal remained CLEAR with 25 operations and zero pending in a
read-only compatibility check; its top-level JSON hashes stayed unchanged.
Provider behavior after locked-volume offlining requires a human-controlled live
test. Interrupted changes are not retried automatically. Embedded immutable
history grows during repeated switches; two-direction mock acceptance does not
prove unlimited switching or bounded journal growth.

### Previous new-array layout checkpoint — 2026-11-17

The user-approved extension selects Mirror or RAID0 / Simple for NEW arrays only.
The existing M: array remains pinned to its recorded Mirror geometry. No existing
array conversion, removal, pool recreation or member replacement workflow was
added. Selecting a layout changes presentation only; deployment still requires
the exact reviewed four members and a separate typed human confirmation.

The shared profiles are Mirror / 2 copies / 2 columns / Fixed and Simple / 1 copy /
4 columns / Fixed. Fresh plans reserve 2 GiB per member: four 26 GiB members plan
48 GiB Mirror or 96 GiB Simple. Provider capacity bounds and actual queried
geometry remain authoritative; unsupported requests stop without automatic
shrinking. Original Mirror plans with the old 1 GiB reserve remain accepted only
through their unchanged receipt-backed historical paths.

Deployment, identity/ownership proof, final revalidation, mutation receipts and
durable stages are shared. Simple creation omits NumberOfDataCopies, but live
verification still requires one actual copy and four actual columns. Simple
requires quiet storage jobs and cannot use the Mirror repair-job exception.
Normal Simple continuation preserves its reviewed size; the historical 48 GiB
revision and finalization paths stay Mirror-only.

The new modules cover 47 focused methods: 14 deployment/profile, eight native
adapter, 14 GUI and 11 recovery cases. Related focused regressions also passed.
All 1315 distinct full-suite methods passed in three isolated groups
(502/333/480), alongside critical Ruff, compilation and whitespace checks.
Development performed no production VHDX source write,
live deployment, reboot or detach. Manual tests require a fresh isolated test
context and four proven unpooled test members, preserving current M: and its
state/evidence. See docs/v0.8.5-report.md for the staged plan.

The latest persisted recovery is dated 16 November at 20:56 Bangkok. It is
historical evidence; fresh read-only recovery inspection establishes current
availability. A compatibility check read the existing PC journal: CLEAR, 25
operations, zero pending, 12 resolved historical operations. Top-level PC JSON
hashes stayed unchanged; this does not constitute a new live-array test.

### Previous v0.8.5 review checkpoint — 2026-11-16

The original 48 GiB two-copy/two-column mirror and NTFS volume were created in
v0.8.4. A recorded successful access restoration returned M: at 12:05 Bangkok on
16 November, operation 90cbab80ce064de99cc5ca72e9719508. Treat that as recorded
evidence; fresh read-only recovery inspection establishes current live state.

The v0.8.5 review corrections add separately confirmed access-only restoration
when all four original members are healthy but their volume has no letter, even
without an earlier failed recovery. They also align backend/summary diagnostics
with current native identities from the existing recovery reconciler. Pending or
untrusted histories remain blocked. Development dispatches no live storage action.
See docs/v0.8.5-report.md for architecture, evidence, validation and manual tests.

The review fixes passed the full 1268-method regression suite. Final canonical
authorization hardening also passed 21 standalone-access and seven receipt tests.
The existing PC journal was inspected read-only and remained CLEAR with 25
operations and zero pending; this does not replace fresh live-array inspection.

### Historical v0.8.4 checkpoint — 2026-11-16

The user-confirmed source log recovery succeeded for all four files in operation
16ef3eac89714d7383990e5a83e77911. Source reattachment operation
2828a0138de84ac5b32b3bd76819205a then stopped after REATTACH_SLOT_1 VERIFIED,
before any Slot 2 intent. Windows rediscovered the original pool with Slot 1's
real Storage UniqueId and three Warning/Lost Communication provider tombstones.
The old guard incorrectly required four real member IDs at that intermediate
stage. No mirror, partition or format was created by this attempt.

The fix adds strict staged observations: live rows require current real native
identity; missing rows are accepted only as exact historical full ObjectId/PD-GUID
aliases with expected type/size, empty DeviceId and Lost Communication. Those
aliases never enter member identity proof. Final success still requires all four
real members and a healthy writable pool. Read-only inspection on the real PC
validated the current Slot 1 native proof, exact old receipt and staged pool.
Windows boot is still 2026-11-14T04:57:49.5000000Z.

A separate typed partial-attachment continuation preserves Slot 1 and attaches
only Slots 2–4. Its authorization and terminal receipt bind the unchanged old
partial receipt. Failed/ambiguous intents and failed resume attempts cannot be
retried automatically. The old partial receipt resolves only after successful
final 48 GiB deployment, with all receipt digests revalidated. Removing either
attachment receipt revokes later completion. No storage mutation was dispatched
by the agent during this correction; Slot 1 remains attached pending human review.
Next live action: reopen updated Administrator GUI, Inspect deployment state,
then Review continuing verified partial reattachment. After ATTACHMENTS VERIFIED,
review the revised 48 GiB plan separately. Do not rerun source log recovery.

Validation passed all 1094 unique full-suite cases in three groups
(428/335/331). The 335-case group was rerun after correcting its expected row
order to match the adapter's canonical sort. All 32 focused attachment/resume
cases and 21 staged-observation/UI cases passed. Static critical checks,
compilation and whitespace checks passed. No additional storage write occurred
on the real PC during these checks.

### Previous log-recovery development checkpoints

Current live blocker after the power event: the updated Administrator GUI passed
host prerequisites but OpenVirtualDisk(GetInfoOnly=True, ReadOnly=True) returned
Windows error 5 during reattachment review, before any attach or confirmation.
Read-only byte inspection found two checksum-valid headers on each original
VHDX; the current sequence is 13 and LogGuid is nonzero on all four. This is a
possible log-replay requirement, not proof of corruption, active log entries or
recoverability. Header observations never replace native ownership proof.
The separate human-confirmed backup/recovery workflow is now implemented; its
source write has not run. Do not retry opening originals writable, repair or
replay logs automatically outside this confirmation flow.
The new vhdx-headers read-only diagnostic captures this evidence without native
opening or writing; generic Access denied now explains this indicator in the GUI
and preserves structured evidence in permanent logs.

Four byte-exact source backups (285,212,672 bytes total) were verified with SHA-256
while all original files were held read-only with write/delete sharing denied.
A separate disposable copy of Slot 1 reproduced readonly error 5, then opened
successfully when only that disposable copy allowed backing-store writes. Its
LogGuid became zero and the original stable VHDX ID/26 GiB size was readable;
it was never attached. Originals, verified backups and historical receipts were
not repaired or modified. The original four-file reattachment remains blocked.
The observability checkpoint passed a full 1016-case run (367/394/255), followed
by 51 focused cases covering the final shared temporary-probe path correction.
One of those cases is new after full-suite discovery: 1017 unique cases are
covered overall. Static checks, compilation and whitespace checks passed.

The current recovery extension reuses existing host identity, cleanup, persisted
plan/manifest fingerprints, original operation chain and same-boot gates. Review
creates byte-exact reference backups and distinct disposable copies, verifies
the recovered copies' stable VHDX IDs/type/size, and requires new typed GUI
authorization. Native information-only source opens permit Windows log replay
only after durable intent and final per-source byte/identity validation. No
attachment, pool creation, partition, format, deletion or automatic restoration
is included. The generic native info reader remains strictly read-only.
An independent write-once vhdx_log_recovery.json marker binds the existing
mutation receipt, so an erased/changed receipt cannot be forgotten. Replay does
not resolve or rewrite original deployment/failed-continuation evidence. A
verified replay receipt binds later explicit attachment and 48 GiB revision.
Recovery post-SHA is required for each still-detached member before attachment;
after attachment, current strong native/file ownership applies because headers
can legitimately change. Incomplete recovery blocks subsequent dispatch.

The real preparation adapter was exercised against all four original files with
strict read guards; all four disposable-copy proofs passed. Original full SHA
values match the earlier preserved backup set and no original writable open or
source mutation was dispatched. A human must reopen the updated Administrator
GUI and confirm source log replay, then attachment and mirror revision separately.

Validation passed all 1058 full-suite cases (422/319/317 isolated groups), then
65 focused cases against the final copy-creation pinning correction. The latter
includes one regression added after full-suite discovery, covering 1059 unique
cases overall. Static critical checks, compilation and whitespace checks passed.
Independent native/service/UI reviews found no remaining blocker within this
limited scope. Final native preparation passed for all four real source files;
an isolated disposable working image also passed the actual strict-guard→native
replay→guard-restoration→readonly postverification cycle. The four production
sources, original deployment document and both old receipt digests remain
unchanged; no source-recovery marker has been created on the real PC.

The new deployment service reuses production VHDX ownership, physical identity,
cleanup gates, revision-checked state and mutation receipts. GUI review and
plan-specific human confirmation authorize a new pool, exact four-member
membership, Mirror / 2 copies / 2 columns / Fixed, GPT partition and NTFS.
Live postconditions and a disposable read/write verification precede COMPLETE.
Persistent attachments survive application handle closure in the current
Windows session. Partial operations retain evidence and require human review.

Development uses mocked storage. The manual live-hardware acceptance plan and
remaining work are in [the v0.8.4 report](docs/v0.8.4-report.md).

Verification on 2026-11-15 covers 923 unique tests, focused deployment/receipt/UI
regressions, static checks and compilation. Read-only live inspection confirms
the required Storage command parameters and one healthy local subsystem.
During development, the real deployment remained NOT DEPLOYED and all existing
PC JSON hashes stayed unchanged.

The user-authorized live attempt on 2026-11-15 reached verified POOL_CREATED,
then stopped before mirror creation. Current state is RECOVERY REQUIRED.
The deployment adapter had used Identifier (API version 2) for ownership;
pool writes changed that value. Read-only inspection found the exact NTFS file
keys, original VirtualDiskId (API version 14), sizes and VHDX types still matched
all four authorized members. Deployment now reuses the existing stable-ID reader
and records its namespace in new reviews. All ownership/exclusion checks remain
required. The fix passed 23 focused tests, static checks and compilation.
The partial pool and original deployment/operation evidence require human review
before further storage mutation.

A controlled continuation now covers a verified POOL_CREATED result from the
original Windows boot with no later pending command. The GUI reviews the exact
existing pool and requires a distinct CONTINUE confirmation. It reuses the
remaining deployment stages and retains the original failed record in history.
Successful continuation receipts cryptographically link their source evidence.
Read-only inspection confirms the real source receipt, four current owned pool
members, zero mirrors and the original boot. Development leaves that live state
unchanged until the user confirms the continuation plan in the GUI.

Continuation verification passed all 942 unique tests, including 14 continuation
service regressions and GUI confirmation/duplicate-dispatch coverage. Focused
receipt tests also cover changed or deleted source evidence after completion.
Static checks, compilation and whitespace checks passed. An incomplete terminal
receipt, changed history or restored old state cannot declare a successful
continuation or authorize another dispatch.

The deployment restart UI now defaults to the VHDX backend. Backend selection
is available while idle even when deployment evidence blocks legacy probes,
host preparation and production mutation. Actual active operations still lock
selection. Regression tests reproduced both the frozen selector and incorrect
startup default before the fix, then passed with legacy writes still disabled.
All 67 focused deployment, startup, cleanup, production, batch and inventory UI
tests passed after this correction, along with static checks and compilation.

The pooled-state presentation now distinguishes a deployment safety lock from
an active worker. Host rows show accepted inventory as observations; the
production page loads the validated manifest through the existing pure snapshot
model and displays four recorded creations without claiming current ownership,
detachment or CanPool. The shared header shows the recorded deployment stage,
and read-only navigation/inspection leads to the deployment workflow. Corrupt
evidence stays locked and cannot retain a continuation button from an older view.
Eight additional regressions cover restart, idle/busy/scan transitions, unavailable
evidence, navigation and presentation performing no state/storage writes.
They also cover failure updating every panel immediately and inspection retaining
an existing evidence block on continuation.

Latest live log review found four connected hosts, four saved production creation
records, 129 resolved cleanup records and no new mutation dispatch or exception.
The original pool remains at RECOVERY REQUIRED / POOL_CREATED pending human review.

Verification covers 952 unique cases across the 950-case full run and the final
eight-case presentation run (six overlapping cases, two added after review).
Two old tests needed maintenance: restart now injects the same production
manifest/service, and host capability wording reflects implemented v0.8.4
deployment with deferred startup recovery. Both passed after correction; the
255-case group containing restart also passed in full on rerun. Static checks,
compilation and visual inspection passed. Real host/manifest/deployment/receipt
JSON hashes stayed unchanged.

The Evaluation / deployment preview subpanes now use the same recorded-deployment
projection. Readiness, requirements, member mapping and steps show the saved pool,
requested geometry and explicit absence of verified mirror geometry at POOL_CREATED.
Backend switches and old plan refreshes cannot replace this with the obsolete
blank BLOCKED / PREVIEW ONLY display. Temporary probe history is identified as
session-only and separate from the production pool. This changes presentation
only; all mutation and confirmation services are unchanged.
All 42 focused presentation/header/backend/cleanup/deployment UI tests passed,
including three new nested-pane regressions. Static checks, compilation and
rendered screenshot review passed.

The human-confirmed continuation on 2026-11-15 at 08:33 Bangkok failed in
New-VirtualDisk with Not Supported / insufficient eligible resources. Read-only
inspection found the same healthy four-member pool and zero virtual disks.
Get-VirtualDiskSupportedSize reports Mirror minimum 2 GiB, maximum 48 GiB and
2 GiB increment, while the authorized request is 50 GiB. These are provider size
bounds, not proof that a particular 48 GiB two-column geometry will succeed.
Deployment now checks these bounds before mirror intent/dispatch and again in
the native command boundary. Recovery inspection exposes the bounds and reason.
It never shrinks the authorized request automatically. The live pending mirror
intent and both historical operations remain unchanged. A human-reviewed revised
plan/reconciliation workflow for this later failed continuation remains required;
the existing original-pool continuation cannot be reused for this state.
Capacity-gate verification passed all 958 tests (277/426/255 isolated groups),
44 focused cases, static checks and compilation. The user selected preparation
of a revised 48 GiB plan for a new GUI confirmation; implementation of that
explicit recovery/review flow follows this capacity checkpoint.

The revised 48 GiB GUI review is implemented. It validates the original pool
receipt plus the exact rejected continuation receipt, binds their hashes and
current state revision, proves four source members and the existing empty pool,
requires no storage jobs and current provider bounds, then requires a distinct
REVISE confirmation. It reuses the five remaining production deployment stages.
Only a durable verified terminal receipt resolves both unchanged historical
operations; missing/tampered history, interrupted receipt or replay stays blocked.

During development the user reported a power surge. Administrator GUI inspection
then returned pool_candidates=[]; non-elevated Windows inspection also no longer
saw the four attached virtual members. All four source VHDX paths still exist,
host Volume GUIDs are unchanged, NTFS DirtyBitSet=False on all four, and Windows
has not rebooted. Those observations do not prove VHDX integrity. Full native
image inspection from the agent process was denied by Windows elevation rules.
The user explicitly chose to retain the 48 GiB plan and stop before reattachment.
No reattachment, pool recreation or other real storage mutation was performed.
The GUI retains a missing-pool lock across ordinary metadata refreshes.
Validation passed the full 974-case suite (264/299/411 isolated groups), plus
two final missing-pool service/UI regressions after the power-event finding.
Static checks, compilation and the rendered confirmation dialog passed.
The live deployment document and failed operation receipt hashes are unchanged.

The user subsequently authorized developing manual reattachment. The new
attachment-only GUI flow is limited to the same boot and this proven original
empty-pool history, with all four owned VHDXs detached. It reuses strong host/file
ownership, state/cleanup gates and native permanent attachment. Fresh typed
confirmation precedes revalidation and each attachment intent. No mirror/pool
creation, partition, format, detach or deletion is part of this operation.
The operation verifies the original pool ID and exact four-member membership,
retains partial attachments on failure, and never retries a dispatched recovery.
The original deployment/failed receipts remain unchanged. A separate successful
recovery receipt binds refreshed transient object/address evidence to unchanged
VHDX/Storage UniqueIds; 48 GiB review validates and binds that receipt afterward.
Changes in any authorized historical receipt are now checked at each boundary,
even if its status changes to a terminal status. No real attachment was run during
development. The user must approve the live GUI attachment-only step.

The final attachment-recovery checkpoint passed all 998 unique automated tests
in three isolated groups (283/442/273), including 22 additions over the previous
checkpoint. Coverage includes attachment-only dispatch, duplicate GUI requests,
stale state/history, missing recovery receipts, partial failure and independent
48 GiB authorization. Ruff critical checks (E9/F63/F7/F82), compilation and
whitespace checks passed. The rendered attachment dialog was inspected. Live
deployment and both source receipt digests remain unchanged; boot time remains
2026-11-14T04:57:49.5000000Z. No real attachment was dispatched.

### v0.8.3 checkpoint

Existing human-confirmed host and production services now persist operation
intent/outcomes, enforce the temporary cleanup gate and expose pending receipts
through read-only diagnostics. Host formatting has an additional post-persistence
inventory check. Production verification binds authorization to the manifest
digest displayed during confirmation. See the [development report](docs/v0.8.3-report.md).

Verification on 2026-11-09 covers all 888 discovered tests. The new-set full
suite passed 887 tests, followed by 20 focused tests after legacy normalization,
including the additional legacy compatibility case.
Read-only operations inspection preserved the existing PC JSON hashes.

Live new-production-generation acceptance passed with user GUI confirmation on
2026-11-09 at 23:52:56 Bangkok time. All four 26 GiB images were created, verified
with CanPool=True and detached cleanly. The previous manifest is preserved.
The read-only inspection following that run found all four files owned and detached.
Cleanup has 105 RESOLVED records and zero pending entries. Session shutdown
completed normally at 00:16:03 on 2026-11-10 with exit code 0.

On 2026-11-14 the live read-only summary found slots 1, 2 and 4 prepared.
Windows did not report the reserved slot 3 device. Its recorded volume was
unmounted, so the four-file ownership check could not complete. All five
state documents validated, all 105 cleanup records were resolved and no write
receipt was pending. The diagnostic process lacked Administrator rights.

The GUI now waits for the first accepted inventory before evaluating host
identity or invalidating saved validation. A completed empty scan still blocks
missing members. In-progress write receipts identify the last intended command
and mark its outcome unverified. Diagnostics also interpret older pending
receipts this way while preserving their original bytes.
All 889 tests passed on 2026-11-14, including startup, empty-inventory and
interrupted-receipt regressions. Static checks and compilation passed.

Later live acceptance on 2026-11-14 passed four-member temporary validation
at 22:32 and owned production verification at 22:36:13 Bangkok time.
All four identities and CanPool=True were proven and all attachments detached
cleanly. Cleanup now has 117 resolved records. Shutdown at 22:37 was interrupted
while inventory was running and lacks a successful session-end receipt.

User-started host, VHDX, cleanup and benchmark workers now share a status-bar
progress indicator, elapsed time and completion sounds with a saved Sound toggle.
Host, validation and production operations have completion summaries.
Success is announced after the worker exits and verified results are available.
Background inspections retain the last visible result. Verification covered
all 894 tests, 41 focused cases and static checks. One subprocess test initially
lacked the test-module import path in the runner and passed with its complete
20-test concurrency module after that environment correction.

Live Host Preparation formatting acceptance and the dedicated human-reviewed
pending-receipt resolution interface remain follow-up work.
Interrupted receipts remain pending until reviewed.

The GUI now offers a human-reviewed new generation when all previous production
files are absent. It preserves the complete predecessor manifest and digest,
uses distinct generation filenames, repeats host/absence/collision checks and
calls the existing creation/verification/detach workflow after typed confirmation.
Historical key formatting is normalized without dropping strong identity fields.
Normal shutdown has explicit stages and an event-loop integration test.

### v0.8.2 checkpoint

The desktop and CLI now share versioned JSONL events and permanent rotating
text logs. Seven read-only commands expose inventory, identity, health,
cleanup, backend readiness, state validation and authorization summaries.
The diagnostic service reuses GUI service decisions and correlates each JSON
response with its durable session and operation records.

Verification on 2026-11-09 covered all 861 discovered tests, including 50
focused logging/diagnostic tests. All seven commands ran against the live
installation. The response and event schemas validated, and all five runtime
state documents retained their pre-check bytes. All four current hosts were
PREPARED, the cleanup journal was clear, and the four production file
observations required review. The standalone CLI has its own session evidence.

The three presentation findings below remain open. The first two safety gates
were addressed as v0.8.3 write-path prerequisites. See the
[v0.8.2 development report](docs/v0.8.2-report.md) for scope and validation.

### v0.8.1 checkpoint

Checkpoint, 2026-11-07. Temporary performance probes completed on all four
USB members after the GPT preparation fix. The host connection review and
post-format four-member validation also completed with all hosts PREPARED and
all temporary disks detached and deleted. Production deployment is preview only.
The production manifest references four VHDX files missing at their saved paths.

Open review findings, in priority order:

1. Addressed in v0.8.3 — check the durable temporary cleanup journal before dispatching a host format.
2. Addressed in v0.8.3 — enforce the same cleanup block on production review, creation and attachment.
3. Show post-format READY only after the corresponding validation receipt is saved.
4. Offer NTFS connection review for eligible members in NEEDS REVIEW.
5. Preserve the original NTFS Volume GUID failure when reporting a host recheck.

Temporary cleanup / Recheck fix (2026-11-06): the latest user log rejected an
incomplete historical receipt immediately, before live absence queries. Native
read-only inspection of the exact saved file identity proved that info version 2
matched the VHDX DataWriteGuid, while version 14 (VirtualDiskId) matched the saved
native ID. Treating the write-dependent identifier as immutable caused the false
image_id change during performance preparation.

Temporary probe Python and embedded C# readers now consistently use version 14,
with an explicit VHDX_VIRTUAL_DISK_ID marker. Legacy production manifest readers
retain version 2; no persisted identities were migrated. The probe orchestrator
confirms the original attachment before performance filesystem preparation, and
preserves its disk receipt when preparation fails. Native/file/mapping checks
still reject actual identity changes before writes, detach or deletion.

Recheck retains the existing background worker and strict absence checks, adds
progress and persistent actionable details, avoids reading the worker-held state
lock on the GUI thread, and replaces stale result text when the blocker changes.
It does not rewrite state on a no-op check or claim fresh absence verification.

Validation: 809 distinct tests passed across the complete suite and corrective
environment reruns. Native Windows device-message/layout tests require the
Windows Qt platform; subprocess tests require src/tests on PYTHONPATH. Initial
offscreen/harness failures are retained in the task logs. Added regressions cover
stable-ID namespaces, performance lifecycle, evidence failures, and async UI.
The reviewed single-probe source pin was updated for the lifecycle change; other
backend/host-formatting source pins are unchanged. No live storage writes ran.

At 02:02 Bangkok time the legacy Slot 1 file still existed and its stable VHDX
ID matched. At 08:09 the original NTFS record was absent on the proven volume.
The authorized recovery for 32cd10ffadf84edcbbcdb546e9f51877 verified that
absence twice, bracketed the physical inventory with two empty native local
loopback enumerations and confirmed all eight disks across Windows providers.
The recovery added evidence bound to the original operation. All 37 records now
resolve after reload. The recovery and related checks passed 116 targeted tests.
In a UI fixture using a copy of the recovered state, the cleanup blocker cleared
and Probe was enabled. The pre-recovery backup is before_absent_recovery_20261106_080938.zip.
The four production VHDX paths in the manifest were separately observed absent
from the four available USB volumes on 2026-11-06.

Background inventory UX/state fix (2026-10-17): the periodic timer and hardware
notifications previously invoked the manual scan path, disabling action controls.
Every completed scan reset both table models/slot selectors and scheduled another
foreground production inspection even when inventory was identical. That caused
visible flicker and repeated readiness/verification reevaluation. Polling itself
did not intentionally increment saved preparation/verification generations.

Polling now publishes one complete immutable inventory payload plus private read-only
production-file observations. Identical/order-only results bypass all model/page/
proof updates. Field changes update existing rows/widgets; selection, tabs and scroll
positions survive. The last-check timestamp is subtle; background scans do not set
the global busy/scanning state. A manual refresh keeps the explicit scanning UI.

All operation types defer new polls; an operation epoch rejects results collected
across a job boundary, including jobs that finished before the result arrived.
Action handlers accept clicks during ordinary polling and retain their own fresh
identity/safety checks. Material host changes explain the changed inputs and clear
dependent four-member evidence. File ownership, write/size or attachment changes
clear only production verification and report fresh current file decisions.
Lightweight observations never establish new host/ownership/CanPool proof; changed
positive evidence goes through the existing full read-only reconciler.

Verification: **377 tests passed** in 142.051 seconds, including fifteen added
polling regressions. Compilation, focused static checks and whitespace checks
passed; frozen probe/backend/Host Preparation hashes match the baseline. Tests
used simulated storage and temporary PC state; no real storage operations ran.

Production state reconciliation / explicit resume fix (2026-10-16): read-only
inspection now checks every authoritative file even for interrupted manifests.
Counts and member status distinguish current native/file ownership proof from
historical creation records. A stale member state cannot hide recorded/proven
creation, and older queued reports cannot regress the displayed manifest.

Explicit RESUME PRODUCTION VHDXS review binds the exact manifest digest/generation,
preserved and missing slots, fresh physical/volume proofs, current-session probe
proof and recalculated common size. Execution repeats those checks, preserves all
owned members and creates only never-created absent targets, then runs the existing
production shared verification and detach workflow. Foreign/changed/attached files,
missing previously owned members and changed size/manifest fail closed. Complete
interrupted sets offer explicit verification only; no recreation or automatic repair.

The current live manifest had advanced past the originally reported three-member
snapshot by the time it was inspected: it records all four created, simultaneous
CanPool=True, clean detach and READY. A fresh native read-only audit independently
proved all four current file identities/UUIDs and detached state, with saved-state
bytes unchanged. The new process correctly displays STALE (explicit verification
required), 4/4 current owned files and no resume action. No real creation, attachment,
detach or pool operation was run while implementing this fix.

Fix validation: **362 tests passed**, including 17 added reconciliation/resume
regressions. Final UI checks additionally passed after tightening the inspection
eligibility display. Compilation, focused static checks and whitespace checks
passed. Frozen source hashes still match. Real resume was not executed; its
creation/verification/failure behavior was exercised with simulated owned files.

Implemented the production-file milestone: separate GUI workflow, explicit review
and typed creation confirmation, current-session prerequisite gate, fresh common
sizing, authoritative Volume GUID paths, collision refusal, sequential expandable
raw VHDX creation, durable PC ownership manifest, exact four-member shared CanPool
verification, and session-owned detach with persistent files retained.

Native Windows Virtual Disk APIs implement only file creation and temporary
attachment. Strong native UUID/file ownership and current image-to-Get-Disk-to-
Get-PhysicalDisk relationships exclude unrelated and physical USB disks. No pool,
mirror, partition, initialization, format or startup integration was added.
Failures stop and retain artifacts for review; no automatic deletion or retry.

Startup reads and checks saved files without attaching. Restart invalidates
session verification; complete owned sets require explicit verification. Host,
Volume GUID, file, size, plan or health changes invalidate readiness. The UI shows
separate created/verified/detached counts and future deployment remains PREVIEW ONLY.
Workers give immediate progress and serialize storage actions. Worker-supplied
manifest snapshots and synchronized atomic PC metadata access avoid Windows
sharing races without retrying persistent operations.

Verification: **345 tests passed**. Tests cover domain safety, native API layouts,
mocked read-only Windows queries, failure/detach cleanup, manifest concurrency and
asynchronous GUI behavior. The frozen temporary probe, four-member probe workflow,
backend and Host Preparation service match the pre-v0.8.1 SHA256 baseline exactly.
No real production VHDX creation/attachment or Storage Spaces operation ran; actual
hardware execution remains behind the user's explicit GUI confirmation.

## Known-good v0.8.0 baseline and earlier audits

Post-format reconciliation fix: all four real hosts are now NTFS / Healthy and
**4/4 PREPARED**, after explicit read-only rechecks and a final fresh inventory.
The failing condition was volume.capacity_bytes <= Win32_DiskDrive.Size. Actual
NTFS volumes exceeded that smaller provider value by 2,652,160 bytes (Slots 1/2/4)
or 5,075,968 (Slot 3), while fitting their current Get-Disk.Size/partition bounds.
Free space was valid throughout; it was not required to equal physical capacity.

host_capacity.py now shares capacity/free validation with production planning:
prefer the uniquely associated current Get-Disk.Size with source/disk/count proof,
require positive measured capacity and 0 <= free <= volume capacity, block unknown,
contradictory or excessive values. Saved physical capacity and all identity rules
remain unchanged. Production sizing uses current usable volume capacity and retains
its growth/overhead/reserve check. Old FAT32 percentage and fixed 256 MiB before/
after assumptions no longer approve/reject freshly observed NTFS completion.
The production UI includes exact Host Preparation reconciliation decisions, so a
latched NEEDS REVIEW cannot be omitted from overall readiness. Recovery preserves
failure history and requires read-only Recheck; it never marks failed work complete
merely because NTFS exists. Fresh physical/GUID/NTFS/health/exclusion checks must pass.

Verification: **301 tests passed**, including ten new post-format regressions and
both-view UI recovery. Compile/static/whitespace checks passed. Live recovery first
proved all protected paths reside on disk 3, outside USB disks 4–7; backed up the
PC preparation file; rechecked each member; recorded PREPARED; and re-enumerated to
confirm all four. slots.json bytes were verified unchanged. No real format, repair,
VHDX lifecycle or Storage Spaces operation ran. A new VHDX validation receipt was
not fabricated or imported; existing session-validation behavior remains frozen.

The earlier audits below record historical states before the user's formatting.

Host Preparation interaction fix: enabled buttons previously disagreed with the
handlers' inventory-scan guard, causing enabled clicks to be silently discarded.
Accepted workers also showed no initial progress during their slow Windows query.
The page now tracks scan, external busy and active-action states separately,
snapshots selectedRows rather than stale currentRow, updates on selection/current
cell changes, and updates existing table items with signals blocked during refresh.
Accepted actions immediately show Rechecking/Recording/Reviewing text and disable
competing controls. Duplicates/invalid requests get visible reasons; completion,
failure, cancellation and worker-start failure restore state without another click.
Post-format validation has a UI wrapper with progress, cleanup of UI state and an
explicit four-PREPARED prerequisite; existing probe execution remains unchanged.
Full suite: **291 tests passed**, including ten new interaction tests using mouse,
keyboard, stale-current-index selection, scan lifecycle, blocked workers plus GUI
heartbeat, duplicate requests and success/failure/cancellation. No real disk actions
were run. Formatting service/safeguards and frozen 8192 MiB probe remain unchanged.

Dirty-filesystem destructive-format policy (2026-10-16): a fresh read-only query
confirmed physical disks Healthy/Online, Win32 status OK, for all four members.
Slots 1/2/4 have filesystem-only Warning/Full Repair Needed with both dirty flags;
Slot 3 is clean. The narrow, fully evidenced FAT32 pattern can now enter review
with status FILESYSTEM DIRTY — DESTRUCTIVE FORMAT MAY CONTINUE WITH EXTRA
ACKNOWLEDGEMENT. A separate unchecked checkbox acknowledges inconsistent filesystem,
damaged/unrecoverable data, and destruction of that filesystem. Backup and typed
confirmation remain mandatory. Unknown, conflicting or missing warning provenance,
physical health problems, identity ambiguity and protected disks still block.
Health evidence is bound to confirmation; final Windows checks enforce disk health,
volume state, uniqueness and exclusions again. Post-format NTFS must remain Healthy.
No auto repair, dirty-bit clear, formatting or production deployment was executed.
Live read-only policy check reproduced the three conditional reviews and one READY;
real slots.json and host_preparation.json bytes were verified unchanged. Frozen
VHDX probe, simultaneous validation and Storage Spaces backend remain unchanged.
Verification after the policy change: full suite **281 tests passed**; Python
compilation, focused static checks and whitespace checks passed. Synthetic Windows
guard tests prove acknowledged dirty dispatch, refusal without acknowledgement,
missing dirty evidence, physical warning, and health changes at final dispatch.

The following records describe the earlier audits before that policy revision.

Health-source audit / diagnostic visibility: the observed BLOCKED state on Slots
1, 2 and 4 is legitimate safety behavior. Get-Volume and direct MSFT_Volume return
health Warning (underlying HealthStatus=1), OperationalStatus Full Repair Needed
(53263 / 0xD00F), and Win32_Volume.DirtyBitSet / Win32_LogicalDisk.VolumeDirty true.
Slot 3 returns Healthy (0), operational OK (2), both dirty flags false. All hosts
are mounted FAT32 and query providers agree; no query errors or fallback produced
the Warning. Win32_Volume.Status itself is null for all four and is not selected.

Disk OK comes from Win32_DiskDrive.Status. Get-Disk and Get-PhysicalDisk both report
Healthy (raw 0), but the existing Find-PhysicalDisk rejects the latter's slightly
different size observations and retains the Win32 fallback. No relaxed matching
or Storage Spaces/probe change was made. Health codes and operational codes are
distinct; the app currently blocks on normalized volume health outside HEALTHY/OK,
not by remapping dirty/operational data. No media-failure conclusion was drawn.

Inventory now carries immutable JSON health-provenance packets through the existing
models. Host Preparation exposes them in Raw health / decision (read-only), with
separate changed-only logs. Missing legacy provenance is labelled unavailable;
it never creates a dirty-bit or API claim. The health acceptance condition and
formatter are unchanged. The larger JSON serialization retains nested raw values
and its encoded inventory command is tested below the Windows command-length limit.

Verification: 271 tests passed, including 10 new health-provenance tests. Live
read-only inventory reproduced raw codes, normalization and existing decisions.
No real formatting, scan/repair, dirty-bit clear, VHDX lifecycle, pool creation or
slot-identity upgrade occurred. Current slots.json bytes stayed unchanged during
the audit. Frozen VHDX probe, simultaneous validation and backend files are unchanged.

Identity-reconciliation fix (2026-10-16): the initial v0.8.0 matcher wrongly required
a nonempty storage_unique_id. This field existed but was optional in v0.7.5.3;
all four actual saved/current values are null. Saved PnP, USB parent, container,
serial and byte capacity each match one current physical member. No normalization
mismatch was the cause. Zero matches were also incorrectly labelled AMBIGUOUS.

The preparation proof now has explicit PROVEN MATCH / NO MATCH / AMBIGUOUS MATCH
results. It requires a complete saved storage-ID/PnP/serial chain or complete
USB-parent/container/PnP/serial chain, model/capacity corroboration, no missing/
conflicting saved evidence, and uniqueness across current members and reservations.
The new physical_identity.py is a pure policy over the existing StorageDevice
model; no second inventory implementation exists. Serial/instance-ID distinctions
are preserved while case, outer whitespace and valid GUID braces are normalized.

Read-only details/logging show normalized comparisons and rejection reasons;
unchanged diagnostics are not logged repeatedly. Explicit legacy-proof recording
adds versioned preparation_identity metadata only after re-query and unique proof.
Original identity/snapshots are preserved; an unavailable Storage UniqueId stays
unavailable. Diagnostic scans never save upgrades. The formatter independently
rejects an unproven physical identity even if typed confirmation data is supplied.

Actual read-only audit: all four physical matches PROVEN; Slots 1, 2 and 4 remain
BLOCKED by host-volume health Warning. Slot 3 is READY FOR PREPARATION. All remain
FAT32 and 0/4 PREPARED. Initial application-path exclusions pass on the captured
inventory, but final Windows backing-disk checks are deliberately not run by
identity diagnostics and remain required before any future format. No formatting,
conversion, initialization, VHDX operation or real saved-slot upgrade was performed.

Fix verification: complete suite **261 tests passed**, including 17 new identity
reconciliation tests. Proven 8 GiB VHDX services remain unchanged. The real
slots.json SHA256 matches the file captured at the beginning of the investigation.

Scope: Safe Host Preparation only. Backend / Deployment now has a separated Host
Preparation page with all four members, details, per-slot persistent stages,
read-only Recheck, and an explicitly confirmed FAT32 → NTFS format worker.
Backup acknowledgement is per member and unchecked; exact typed confirmation is
required. Backup verification/copy/restoration are not implemented or claimed.
There is no Format All or automatic continuation to another member.

The existing StorageDevice/HostVolume detector and SlotStore identities are reused.
Slot assignments retain preparation_reference so routine reconciliation cannot
replace the safety baseline. Preparation compares all saved strong anchors,
serial/model/capacity and current associations; conflict, ambiguity or unknown
protection blocks. The Windows adapter reruns the existing inventory inside its
process, checks protected path backing disks and exact partition/volume objects,
and formats only the verified volume CIM object. No repartitioning or disk clean
path exists. Administrator rights and a working Storage provider are required.

The worker journals FORMATTING before dispatch, then REDISCOVERING, REVALIDATING
and PREPARED only from observed results. Physical identity owns the slot; old
Volume GUIDs are historical and current NTFS GUID/capacity/free space are queried
again. Failed/unfinished work requires explicit read-only review and never triggers
automatic format retry. App UI jobs are serialized; an interprocess store lock
and Windows helper lock preserve the single-member boundary even when the helper
outlives a forcibly closed GUI. Stage records live beside slots.json in
host_preparation.json. Persistent PREPARED is checked against current inventory.

The page derives a fresh post-format size with the unchanged v0.7.5.3 formula.
All four prepared hosts are required for its next-validation action. Earlier
four-member proof is invalidated before preparation/recheck. Successful subsequent
validation records timestamp/generation/new host snapshots for audit only; fresh
session evidence remains mandatory. Host changes invalidate session proof even
if later reverted. The existing legacy capability controls remain available.

Frozen: 8192 MiB temporary dynamic probes, VHDX identity/CanPool/cleanup services,
four-member temporary lifecycle, benchmark/sequential averaging and shared planner.
Production creation, pool/mirror/final-volume creation and startup persistence are
NOT IMPLEMENTED. Existing production command text remains PREVIEW ONLY.

Implementation checks use fake formatting/inventory, synthetic Windows PowerShell
storage functions and UI tests. No live physical formatting, VHDX probe, pool or
startup configuration was executed. Actual host migration/hardware acceptance
is not yet verified. See README for the user workflow and limits.

Verification on 2026-10-16: complete unittest suite **244 tests passed** (the 216
baseline tests plus 28 host-preparation tests). Compilation, selected unused/
undefined-code checks and git whitespace checks passed. Runtime and installed
editable package metadata both report 0.8.0. Host Preparation was visually checked
with synthetic members at 1280×720 and 1366×768. The vhdx_probe.py,
vhdx_together.py and raid_backend.py implementations have no changes from baseline.

## Historical v0.7.5.3 checkpoint

Version 0.7 milestone closed on 2026-10-13 at the user's request. This checkpoint
includes all completed changes through v0.7.5.3. Production deployment remains
PREVIEW ONLY; no v0.8 work or production/destructive action has been enabled.

Production sizing is now conservative: reserve max(2 GiB, 8% of the smallest
usable host), subtract an additional 256 MiB VHDX/filesystem allowance, and
round logical capacity DOWN to 256 MiB. For ~28.64 GiB this calculates 26 GiB
per member, not a hard-coded size. The same reserve/overhead feeds existing
full-growth free-space checks. Capacity estimates reuse the calculated logical
size; mirror/layout assumptions and formulas are unchanged. Pre-format warnings,
post-format recalculation and migration command placeholders remain mandatory.

Overview and Benchmarks are separate full-width tabs again. Existing panel/model
instances, aliases, selection, button and batch signals are reused; no duplicate
results or slot state. The merged-page wrapper and its column reordering were
removed. Planner/failure tabs still use dynamic insertion before Backend /
Deployment and share one workspace. Runtime, project and installed package
metadata report 0.7.5.3. Regression tests were updated for separate tabs and
extended for switch persistence, sizing/overhead, rounding and representative
small/large capacities. No production/destructive execution or v0.8 work exists.

Preview/readiness presentation cleanup only. The old VHDX deployment-preview
generator (which stopped at FAT32 blockers and used letter-based mapping) was
removed; backend Deployment preview now reuses the production planner's canonical
preview. Current letters are display-only, Volume GUIDs authoritative, and file
paths deterministic. Blocked plans show the complete future procedure under
PREVIEW ONLY — BLOCKED — DO NOT EXECUTE. For filesystem migration, command
templates use revalidated Volume GUID/recalculated sizing placeholders. Both
preview and readiness details label current sizing as a pre-format estimate and
require fresh capacity/free-space/reserve/VHDX sizing after formatting and user
data restoration. Sizing formulas, validation state, probe/benchmark lifecycle,
CanPool and RAID logic remain unchanged. Six regression tests cover the shared
blocked preview, GUID identity, no carried-forward sizing, fresh measurements,
read-only UI and no storage-command execution. The earlier summary cleanup remains:

Presentation cleanup: one backend capability label, production summary based on
the existing active filesystem/saved-plan blocker categories, and separated
per-slot operation headings. Validation, sizing, saved plans, RAID calculations
and deployment execution behavior are unchanged.

With explicit user approval, temporary performance-test preparation now formats
the already verified temporary VHDX partition before assigning its drive letter.
Previously New-Partition assigned the letter while the volume was still RAW,
allowing Explorer to show a format prompt. Physical USB letters/partitions,
capability-only probing, CanPool and shared detach/delete cleanup are unchanged.
No live physical/VHDX performance test was run during this fix; prompt suppression
needs user verification. Regression tests capture the generated preparation script
and assert identity guards, stop-on-error, format-before-letter ordering and letter
re-query. The v0.7.5 production planner remains in place:

Adds preview-only production readiness and layout planning in
`services/production_planning.py`, presented by a dedicated
`ui/production_readiness.py` tab. Existing physical safety/member selection and
four-member proof are reused; production evidence additionally binds the saved
plan, Volume GUIDs, filesystems and capacities captured at validation start.
No evidence survives restart. Recomputed readiness separates backend SUPPORTED
from production BLOCKED (including FAT32), reports host free space and derives
equal dynamic VHDX sizes from the smallest usable host with explicit reserves.
Read-only Win32_Volume inventory supplies GUID/filesystem/capacity/free-space
facts. Missing/ambiguous/mismatching volume associations fail closed.

The future layout is two-way mirror / RAID10-like, two data copies/two columns,
not fixed RAID10 pairs; one member failure is guaranteed tolerable, two are not.
Capacity estimates and conditional DiskPart/PowerShell/startup instructions are
TEXT ONLY. Final mount point remains unconfigured (WARNING after other checks
pass). No production storage executor or enabled deployment button exists.
Temporary lifecycle, eligibility queries, RAID formulas and benchmark behavior
are unchanged. The previous 0.7.4.1 bugfix remains in place:

Fixes the deployment-planning prerequisite state: a clean, identity-verified 4/4
simultaneous CanPool success now counts as sufficient capability evidence. The
latest four-member result is retained separately in VhdxStorageSpacesBackend for
the current session and is bound to the test's physical-slot identities. A later
failed result, worker error, or mismatching current identity invalidates that
evidence. Independent single-slot probe behavior is preserved. No capability
state is persisted or inferred from saved plans on restart. All four FAT32
production blockers remain unchanged; lifecycle, CanPool queries, calculations,
and deployment behavior are unchanged by this bugfix.

The v0.7.4 capability workflow remains in place:

Adds Validate 4 VHDXs Together: a separate temporary capability workflow in
`services/vhdx_together.py` with a dedicated Qt worker. It preflights all four
members before creating one uniquely owned 8 GiB expandable VHDX per USB, attaches
all four, validates image-path/disk/Storage Spaces identities and CanPool from a
shared snapshot, rechecks all image links, then detaches/deletes every owned file
in `finally`. Creation/attachment commands are sequential; only the attachment
set is simultaneous. It never benchmarks, initializes, partitions, formats or
creates a pool. Failure stages and per-member cleanup are logged; residual files
or potentially attached members block further VHDX operations in the session.
The compact result table is in the Four-member validation result tab. READY
requires verified simultaneous eligibility and successful cleanup. FAT32 remains
separately blocked for production deployment. The user's initial 2026-10-13 log confirms
all four VHDXs attached simultaneously, their image paths verified, and cleanup
succeeded. A Windows PowerShell 5.1 JSON-array wrapper bug made the shared
physical-disk rows appear as one `{value, Count}` object, producing UNKNOWN
CanPool results. The query now explicitly enumerates decoded array members.
Malformed records are logged as query failures instead of misleading READY
objects. A regression test runs the actual Windows PowerShell serializer on
synthetic four-disk data; other tests use fake Windows providers and tiny fixture
files in temporary directories. The user subsequently confirmed the corrected
live test with a screenshot showing 4/4 members READY simultaneously, all four
identities verified, CanPool=True, and all temporary VHDXs detached/deleted.

The v0.7.3 batch behavior remains in place:

Adds sequential Benchmark All, Probe All 4, and Run Performance Test All controls.
The existing single-run workers/backend functions perform every run and its
cleanup. Benchmarks and VHDX performance support 1/3/5 repetitions; arithmetic
means are calculated separately in `services/batch_results.py`. Benchmark means
are persisted with optional run-count/individual-run fields in the existing
schema. VHDX mean results are shown in a compact session table and individual
runs are logged. Jobs share one UI busy boundary. Cancellation and window close
finish the current batch run and cleanup; cleanup failure stops the batch.
Backend / Deployment uses side-by-side probe and results/deployment areas, with
balanced performance columns and local detail scrolling instead of a whole-page
vertical scrollbar. Requirements, disk mapping, and deployment preview are
available in the right-hand tabbed detail area.

The v0.7.2 capability fixes below remain in place:

The Probe VHDX Backend button now always uses an 8 GiB expandable disk on the
selected filesystem, including FAT32, mixed, or unknown filesystems. It does
not fall back to 512 MiB based on the filesystem. The capability-only probe
inspects the blank virtual disk without allocating/filling its logical capacity.
The existing free-space preflight still requires 8 GiB plus a 512 MiB reserve.
Capability is accepted only from an
independently matched file-backed physical-disk record. The UI and logs expose
disk size and Windows rejection details. A negative undersized or
capacity-constrained probe is inconclusive, rather than evidence that every
VHDX-backed backend is unsupported.

The affected Windows 10 22H2 Storage Management path was repaired by restoring
the missing installed `mispace.mof` registration/classes after backing up WMI.
Live NTFS tests then returned `CanPool=False / Insufficient Capacity` for a
512 MiB expandable VHDX and `CanPool=True` for an 8 GiB expandable VHDX. Both were
detached/deleted, and disk, partition, and filesystem inventories were unchanged.
No actual pool or production array has been created.

The current work adds an explicitly initiated, temporary VHDX-backed Storage
Spaces capability and performance probe. Production deployment remains dry-run
only and physical USB disk structure and existing files are never modified.

## Project purpose

USB Array Manager is a Windows desktop portfolio application for inventorying and
qualifying USB flash drives that may eventually be used in a redundant storage
array. It currently detects USB storage, assigns persistent logical slots,
benchmarks mounted filesystems safely, and simulates RAID10 layouts and failures.

It does **not** create or manage a real RAID array. The current emphasis is on
safe observation, repeatable device identity, measurement, and planning.

## Supported environment and dependencies

- Windows 10 or later
- Python 3.12 or later
- PySide6 `>=6.7,<7`
- Windows PowerShell (`powershell.exe`) and built-in CIM/Storage/PnP commands
- Python standard library, including `ctypes` for the limited Windows file-I/O
  wrapper used by benchmarks

There is no third-party WMI package and no RAID library.

Install and run:

```powershell
py -3.12 -m pip install -e .
py -3.12 -m usb_array_manager.app
```

Run the console inventory with `py -3.12 -m usb_array_manager`. Run tests with:

```powershell
py -3.12 -m unittest discover -s tests -v
```

## Architecture and folder structure

```text
usb-array-manager/
├── pyproject.toml
├── README.md
├── PROJECT_STATE.md
├── src/usb_array_manager/
│   ├── app.py                         # PySide6 application entry point
│   ├── __main__.py                    # Console inventory entry point
│   ├── models/
│   │   ├── storage_device.py          # Normalized device record
│   │   ├── benchmark_result.py        # Persisted benchmark result
│   │   ├── raid_plan.py               # Planner estimates and suggestion models
│   │   ├── raid_failure.py            # Failure-simulation result models
│   │   ├── raid_backend.py            # Backend capability/dry-run models
│   │   ├── vhdx_probe.py              # Temporary VHDX probe/result models
│   │   └── saved_raid10_plan.py        # Durable plan and readiness models
│   ├── services/
│   │   ├── windows_cim.py             # Read-only Windows device discovery
│   │   ├── device_monitor.py          # WM_DEVICECHANGE event filter
│   │   ├── slot_store.py              # Persistent slot identity and JSON store
│   │   ├── benchmark.py               # Safe filesystem benchmark orchestration
│   │   ├── windows_unbuffered_io.py   # Windows unbuffered/write-through file I/O
│   │   ├── benchmark_store.py         # Latest result per slot in JSON
│   │   ├── batch_results.py           # Pure arithmetic means of completed runs
│   │   ├── raid10_planner.py          # Pairing search, formulas, and warnings
│   │   ├── raid10_failure_simulator.py# Pure failure/degraded-mode simulation
│   │   ├── raid10_plan_store.py        # Atomic, versioned logical-slot plan
│   │   ├── raid10_readiness.py         # Strict read-only preflight rules
│   │   ├── raid_backend.py             # Backend capability and dry-run checks
│   │   └── vhdx_probe.py               # Restricted temporary VHDX workflow
│   └── ui/
│       ├── main_window.py             # Inventory, slots, benchmark workflow
│       ├── device_table_model.py      # Inventory/benchmark table model
│       ├── device_tabs.py             # Separate Overview, Benchmarks, and other tab layouts
│       └── raid10_planner_dialog.py   # Planner and failure simulator GUI
└── tests/                             # unittest coverage for every service/UI seam
```

The design separates immutable data models, platform/service logic, and PySide6
UI. Device discovery, benchmarks, and temporary VHDX probes run in `QThread`
workers so the GUI remains responsive. RAID calculations and failure simulations
are pure Python services and do not touch disks.

## Implemented features

### v0.1 — USB inventory

- Detects connected USB storage through `Win32_DiskDrive` and associated
  partition/logical-disk CIM records.
- Displays model, serial, capacity, drive letters, physical device path, VID/PID,
  and connection state.
- Provides console and GUI inventory views.

### v0.2 — Storage details, monitoring, and logical slots

- Adds BusType, MediaType, CanPool, and HealthStatus where Windows exposes them.
- Listens for `WM_DEVICECHANGE` arrival/removal/device-tree changes, debounced by
  500 ms, then rescans inventory.
- Runs a 30-second reconciliation scan as a fallback for missed Windows events.
- Supports persistent Slot 1 through Slot 4 assignments.
- Prevents two devices from reserving the same slot.
- Keeps a reserved, disconnected row visible and recognizes the device again
  after reconnection.

### v0.3 / v0.3.1 — Benchmark and qualification

- Benchmarks one connected, assigned, mounted slot at a time.
- Measures sequential read, average sequential write, initial burst write,
  sustained write, and write stability.
- Offers an optional lightweight random 4K read/write test.
- Shows progress, supports cancellation, and cleans up after success, failure,
  or cancellation.
- Stores the latest valid result per slot and displays `GOOD`, `SLOW WRITE`,
  `SLOW READ`, `UNSTABLE`, or `NOT TESTED`.
- Measurement method version 2 uses unbuffered reads and write-through writes;
  older cached results are deliberately ignored.

### v0.4 / v0.4.1 — Read-only RAID10 planner

- Selects an even number of connected logical slots and permits manual mirror
  pair assignment.
- Calculates per-pair and whole-array capacity/performance estimates.
- Warns about capacity mismatch, speed mismatch, slow bottlenecks, disconnected
  devices, and missing benchmarks.
- Exhaustively evaluates valid mirror layouts and explains the suggested layout.
- Labels performance as estimates, not guaranteed RAID performance.

### v0.4.2 — Failure/degraded-mode simulator

- Marks any selected member as `Simulated failed`; this changes simulation state
  only.
- Shows `HEALTHY`, `DEGRADED`, or `FAILED` per mirror pair and for the array.
- Explains availability, remaining members, lost redundancy, at-risk pairs, and
  whether another failure can be tolerated.
- Estimates healthy/degraded read performance from saved benchmark data.
- Includes `Reset simulated failures`.
- Planner GUI is horizontally split: sections 1–3 on the left and section 4,
  warnings, and assumptions on the right. Native minimize, maximize/restore, and
  close title-bar buttons remain enabled.

### v0.5 — Persistent plan and readiness validator

- Saves one versioned RAID10 mirror layout atomically as logical slot numbers.
- Reloads the saved layout and reconciles it with current slot reservations.
- Reports `READY`, `WARNING`, or `NOT READY` with explicit preflight reasons.
- Uses a 30-day benchmark freshness warning and relies on slot reassignment to
  invalidate benchmark results for a changed member.
- Detects missing, disconnected, ambiguous, unhealthy, unbenchmarked, stale,
  slow, unstable, and capacity-mismatched members.
- Exports a plain-text plan/readiness summary for project documentation.

### v0.5.1 — Tabbed UI organization

- Separates Overview, Benchmarks, RAID10 Planner, Failure Simulator, and Logs /
  Details into five top-level tabs.
- Keeps planner and failure pages connected to one shared current estimate and
  simulated-failure state.
- Adds focused overview and benchmark table models while preserving the original
  combined model for compatibility.
- Records meaningful hot-plug, reconciliation, slot, benchmark, plan, and
  validation events without logging unchanged periodic scans.
- Keeps the window usable at a 1050 × 650 minimum size and preserves all v0.5
  service, safety, persistence, readiness, and calculation behavior.

### v0.5.2 — Final UI polish

- Formats benchmark timestamps as readable local date/time values with timezone.
- Shortens identity text in the Overview table and exposes complete identity
  fields through tooltips.
- Compacts RAID10 drive selection and pairing controls to remove unused vertical
  space.
- Verifies populated layouts at 1280 × 720 and 1366 × 768.
- Preserves the single shared Planner/Failure Simulator plan and failure state.

### v0.5.3 — Timestamp and simulator sizing fixes

- Renders benchmark timestamps as local `YYYY-MM-DD HH:MM` values without
  changing persisted ISO timestamps.
- Uses stable `ResizeToContents` policies for compact Failure Simulator columns
  and `Stretch` for the final read-estimate column.
- Reapplies the shared header policy whenever simulation rows are refreshed so
  repeated resets, checkbox changes, tab switches, and planner refreshes cannot
  collapse the table toward the left.

### v0.6 — Backend capability and dry-run planning

- Adds a GUI-independent `RaidBackend` abstraction and a read-only Windows
  Storage Spaces capability implementation.
- Extends inventory with disk number, removable/fixed state, boot/system flags,
  read-only/offline state, partition count/style, filesystems, and operational
  status using read-only Windows queries.
- Adds a Backend / Deployment tab showing status, explanations, requirements,
  blockers, physical mappings, and future operations for the saved plan.
- Produces a PowerShell outline only as text labeled `PREVIEW ONLY — NOT
  EXECUTED`.
- Blocks system/boot disks, duplicate physical identities, disconnected or
  ambiguous members, and saved-plan mapping mismatches.
- Deliberately provides no execution API and no Create RAID control.

### v0.7.1 — VHDX-backed Storage Spaces evaluation

- Adds a second Windows `RaidBackend` implementation for VHDX-backed members.
- Probes one selected mounted USB slot using a unique temporary VHDX file.
- Performs an Administrator-token preflight before creating any probe folder or
  file and reports `NEEDS ADMINISTRATOR` when elevation is required.
- Falls back to read-only `Win32_DiskDrive` snapshots when the Windows Storage
  CIM provider cannot enumerate disks, then independently tries
  `Get-PhysicalDisk`, the primordial-pool pipeline, and direct
  `MSFT_PhysicalDisk` CIM for `CanPool`; unmatched capability remains unknown.
- Queries the attached virtual disk's identity, BusType, MediaType, CanPool,
  operational status, health, and Storage Spaces eligibility.
- Guarantees detach/delete attempts through cleanup-finally handling and reports
  any leftover path prominently.
- Optionally benchmarks direct USB and the temporary VHDX filesystem and reports
  read/write/sustained-write overhead.
- Initializes and formats only the disposable virtual disk for the optional
  performance test; no physical disk number is accepted for that workflow.
- Blocks FAT32 production plans without formatting or converting the USB drive.
- Generates a four-member production mapping as preview text only; it creates no
  production VHDX files, pool, or virtual disk.

## Important design decisions

1. **No drive-letter or PHYSICALDRIVE identity.** Both can change after reboot or
   reconnection and are display/current-access properties only.
2. **Layered identity with unambiguous matching.** A field is accepted only when
   its value maps to exactly one unmatched connected device and one unmatched
   saved slot. This avoids silently assigning identical devices to the wrong slot.
3. **Serial number is evidence, not authority.** It is only part of a composite
   fallback fingerprint because USB firmware may omit, clone, or alter it.
4. **Atomic local persistence.** JSON is written to a temporary file, flushed and
   `fsync`ed, then replaced atomically. Invalid JSON is reported rather than
   silently overwritten.
5. **Event plus reconciliation model.** Windows device events provide normal fast
   updates; periodic scans recover from missed or coalesced events.
6. **No raw-disk benchmarking.** Benchmarks operate only on a uniquely named file
   inside a mounted filesystem and require explicit confirmation.
7. **Pure planning services.** RAID formulas, pairing search, and failure rules
   consume models and return models; they contain no disk-management calls.
8. **Unknown data stays unknown.** Array totals that require missing capacity or
   benchmark values are reported unavailable rather than guessed.
9. **Production backend planning has no executor.** Backend assessment consumes
   immutable inventory data and returns immutable display models. The v0.7.1
   executor is restricted to one uniquely named temporary VHDX and cannot create
   production members or a Storage Spaces pool.

## Persistent slot identification strategy

Slot mappings are stored at:

```text
%USERPROFILE%\Documents\USBArrayManager\slots.json
```

An older `%LOCALAPPDATA%\USBArrayManager\slots.json` is copied to the visible
Documents location when needed; the legacy copy is not deleted.

`SlotStore` normalizes identity text and attempts matches in this order:

1. `storage_unique_id`, prefixed with its Windows `UniqueIdFormat`
2. PnP `container_id`
3. parent `usb_device_id`
4. disk `pnp_device_id`
5. SHA-256 composite fingerprint of model, capacity, VID, PID, and serial
6. PnP `location_paths`

At every layer, a match is used only when unique on both sides. Already matched
devices and slots are removed before the next fallback. Saved records also retain
a last-known device snapshot so a disconnected reserved slot can still be shown.

This strategy tolerates drive-letter and `PHYSICALDRIVE` renumbering and usually
handles duplicate serials via stronger Windows identities. It cannot guarantee a
stable identity when a cheap device exposes no unique ID and multiple units have
the same model/capacity/VID/PID/serial. The final location-path fallback can also
change if the device is moved to another USB port or hub topology.

## Local persisted data

- Slots: `%USERPROFILE%\Documents\USBArrayManager\slots.json`
- Benchmarks: `%USERPROFILE%\Documents\USBArrayManager\benchmark_results.json`
- RAID10 plan: `%USERPROFILE%\Documents\USBArrayManager\raid10_plan.json`

Benchmark results are associated with logical slot numbers. Reassigning or
unassigning a slot removes affected saved benchmark results to prevent results
from following the wrong physical device.

## Benchmark methodology

Default settings:

- Temporary file: 1 GiB
- Sequential transfer block: 4 MiB
- Write sample window: 64 MiB
- Burst region: first 64 MiB
- Free-space reserve: 512 MiB, so at least 1.5 GiB must be free
- Optional random test: 256 deterministic 4 KiB operations

Workflow:

1. Confirm the drive has a mounted root and enough free space.
2. Confirm all transfer sizes align with the filesystem sector size.
3. Create a unique `.usb_array_manager_benchmark_<uuid>` directory and test file.
4. Sequentially write the file using Windows unbuffered, write-through I/O.
5. Report burst speed from the first 64 MiB, average write from the whole file,
   and sustained speed from the remainder after the burst region.
6. Calculate write stability as the coefficient of variation of 64 MiB write
   samples after the burst region.
7. Read the file sequentially with unbuffered I/O to avoid a false result from the
   Windows file cache.
8. If selected, run 256 random 4K writes and reads at reproducible offsets and
   report IOPS.
9. Delete the temporary file and directory in `finally`, including cancellation
   and error paths. Cleanup failure is surfaced as an error.

Speeds use decimal MB/s (`bytes / 1,000,000 / seconds`). Qualification is applied
in this priority order:

- `UNSTABLE`: write-sample coefficient of variation `>= 0.50`
- `SLOW WRITE`: sustained write `< 20 MB/s`
- `SLOW READ`: sequential read `< 50 MB/s`
- `GOOD`: none of the above

Burst speed represents the fast initial region, which may benefit from a flash
device's SLC/controller cache. Sustained speed excludes that first region and is
more useful for comparing longer writes, but a 1 GiB test can still be too short
to exhaust large device caches. Results are qualification estimates, not
laboratory measurements.

## RAID10 planner formulas and assumptions

For mirror pair members `a` and `b`:

- Usable capacity: `min(capacity(a), capacity(b))`
- Estimated sustained write: `min(sustained_write(a), sustained_write(b))`
- Conservative read: `min(sequential_read(a), sequential_read(b))`
- Theoretical maximum read: `sequential_read(a) + sequential_read(b)`
- Capacity waste: `abs(capacity(a) - capacity(b))`

For the complete array of striped mirror pairs:

- Total raw capacity: sum of every selected member capacity
- Total usable capacity: sum of pair usable capacities
- Capacity efficiency: `total_usable / total_raw * 100`
- Estimated sustained write: sum of pair estimated sustained writes
- Conservative read: sum of pair conservative reads
- Theoretical maximum read: sum of pair theoretical maximum reads

If any required input for a total is unknown, that total is unavailable. Writes
must reach both members of a mirror, so the slower member limits a pair. Reads
may be distributed across mirror members, but that depends on a future RAID
implementation. The planner assumes mirror pairs can be striped in parallel.

These formulas do not cap results for shared USB hub bandwidth and do not model
USB topology, controller overhead, filesystem, workload, queue depth, thermal
throttling, or real RAID implementation behavior.

## Pairing optimization logic

`suggest_mirror_pairing()` recursively enumerates every perfect matching of the
selected drives. Four drives have exactly three valid mirror-pair layouts.

For each candidate:

- Write score = sum of the slower sustained-write result in each pair.
- Capacity waste = sum of the absolute capacity difference inside each pair.

Selection rules:

1. With complete sustained-write data, find the maximum write score.
2. Treat candidates within `max(1.0 MB/s, 5% of the best score)` as near-tied.
3. Among near-tied candidates, choose the least capacity waste.
4. Then prefer the higher write score and finally a deterministic slot-number
   signature.
5. If any selected drive lacks sustained-write data, do not guess throughput;
   minimize capacity waste and use the slot signature as the deterministic tie
   breaker.

The GUI reports how many layouts were evaluated and whether the result was the
highest write estimate, a near-best lower-waste layout, or a capacity-only
fallback caused by missing benchmarks.

## Failure and degraded-mode simulation rules

For each mirror pair:

- `HEALTHY`: no simulated failures; two working members.
- `DEGRADED`: exactly one failed member; the surviving member provides data but
  the pair has no redundancy.
- `FAILED`: both members failed; that pair's striped data has no surviving copy.

For the complete RAID10 array:

- `HEALTHY` when every pair is healthy.
- `DEGRADED — data still available` when one or more pairs are degraded and no
  pair has failed.
- `FAILED — data unavailable` as soon as any one mirror pair loses both members.

Healthy-pair read estimates use the planner's conservative minimum and
theoretical sum. A degraded pair uses the surviving member's sequential-read
result for both conservative and maximum read. Complete degraded read estimates
sum the available pair estimates. If a pair has failed, array read estimates are
unavailable.

Failure tolerance text is intentionally conditional: after one member fails,
another failure is safe only if it occurs in a still-healthy pair. If every pair
is degraded, any additional failure causes array failure.

## Safety rules

- Never format, partition, initialize, erase, mount, unmount, or alter a disk.
- Never open a raw physical disk for benchmark writes.
- Never implement real RAID or rebuild operations without a new, explicit user
  request and a separate safety design/review.
- Device inventory must remain read-only.
- Planner and failure controls must remain simulation-only and clearly labeled.
- Require explicit confirmation immediately before every write benchmark.
- Require a mounted filesystem, sufficient free space, and aligned transfers.
- Always attempt temporary benchmark cleanup on success, cancellation, or error.
- Do not guess missing identities, capacities, or performance results.
- Preserve and debug existing working modules rather than rewriting the project.

## What is still read-only

The following never modify USB-drive contents:

- USB detection and inventory queries
- Bus/media/health metadata collection
- Connection monitoring and reconciliation scans
- Logical slot matching and disconnected-slot representation
- RAID10 capacity/performance planning
- Pairing optimization
- Failure/degraded-mode simulation

Slot and benchmark-result stores write JSON only to the user's Documents folder,
not to USB media. The **benchmark is the sole feature that writes to a USB
filesystem**: it writes only its temporary test file after confirmation and then
deletes it. No feature writes raw sectors or changes storage configuration.

## Known limitations

- Windows-only; discovery depends on Windows PowerShell, CIM, Storage, and PnP
  provider behavior.
- The `Get-PhysicalDisk` correlation is heuristic: disk number plus size first,
  then unique serial plus size. Some USB bridges may not expose Storage fields.
- Detection is not instantaneous in every case; event handling still performs a
  full PowerShell inventory scan, with a 30-second fallback scan.
- There are exactly four logical slots.
- Weak/duplicated USB firmware identities can remain ambiguous. Location paths
  can change when a device moves ports.
- Only the latest benchmark/average per slot is stored, with individual runs for
  that average; there is no cross-batch history, trend view,
  thermal monitoring, or test-profile selection.
- Benchmark results require a mounted writable filesystem and free space. A
  sudden unplug or power loss during a benchmark is outside the application's
  control.
- A 1 GiB sustained test may not expose long-duration cache exhaustion or thermal
  throttling. The random 4K test is intentionally lightweight.
- Benchmark values belong to the current filesystem/device path and can be
  affected by other system activity.
- RAID10 plans and simulated failure selections are not persisted between app
  sessions.
- The planner allows a two-drive single mirror for experimentation but warns that
  conventional RAID10 normally uses at least four drives.
- Performance estimates ignore shared 10 Gbps hub contention and cannot predict
  the behavior of a future RAID engine.
- There is no real RAID creation, write path, parity/mirroring engine, rebuild,
  scrub, failure detection, or recovery workflow.

## Exact next recommended milestone

### Next — USB-hosted VHDX validation

Validate temporary VHDX capability reporting across more Windows editions, USB
filesystems, DiskPart behavior, and Storage cmdlet versions. Do not add production RAID execution
until the privilege model, recovery behavior, destructive confirmation flow, and
independent safety review have been explicitly specified.

## Important files and functions to inspect first

1. `src/usb_array_manager/ui/main_window.py`
   - `MainWindow.__init__()` — assembles monitoring, persistence, and actions.
   - `MainWindow.refresh_devices()` / `_show_devices()` — scan/reconcile flow.
   - `MainWindow._assign_selected_slot()` — assignment and benchmark invalidation.
   - `MainWindow._start_benchmark()` — safety check and confirmation boundary.
   - `MainWindow._open_raid10_planner()` — planner handoff.
2. `src/usb_array_manager/services/windows_cim.py`
   - `detect_usb_storage_devices()` and `_record_to_device()` — authoritative
     inventory normalization.
3. `src/usb_array_manager/services/slot_store.py`
   - `_IDENTITY_MATCH_ORDER`, `SlotStore.reconcile()`, `SlotStore.assign()`,
     `_identity_from_device()`, and `_match_assignments()`.
4. `src/usb_array_manager/services/benchmark.py`
   - `BenchmarkSettings`, `check_benchmark_target()`, `run_benchmark()`,
     `_sequential_write()`, `_sequential_read()`, `_random_4k()`, and
     `qualify_result()`.
5. `src/usb_array_manager/services/windows_unbuffered_io.py`
   - Verify Windows flags, aligned buffers, sector alignment, and cleanup before
     changing benchmark behavior.
6. `src/usb_array_manager/services/benchmark_store.py`
   - `BenchmarkStore.load_all()` deliberately accepts only measurement method 2.
7. `src/usb_array_manager/services/raid10_planner.py`
   - `estimate_raid10()`, `_estimate_pair()`, `suggest_mirror_pairing()`,
     `_all_pairings()`, and `_select_candidate()`.
8. `src/usb_array_manager/services/raid10_failure_simulator.py`
   - `simulate_failures()` and `_simulate_pair()` contain all status rules.
9. `src/usb_array_manager/ui/raid10_planner_dialog.py`
   - Current two-column planner/simulator presentation and manual pairing logic.
10. Tests to read alongside each service:
    - `tests/test_slot_store.py`
    - `tests/test_benchmark.py` and `tests/test_benchmark_store.py`
    - `tests/test_raid10_planner.py`
    - `tests/test_raid10_failure_simulator.py`
    - `tests/test_raid10_planner_dialog.py`
11. `src/usb_array_manager/services/raid_backend.py`
   - `RaidBackend` deliberately exposes assessment only; there is no execution
     method.
   - `WindowsStorageSpacesBackend.assess()` owns backend safety validation and
     dry-run generation.

Before making the next change, run the full test suite and check `git status` so
this handoff document is not mistaken for an already committed file.
