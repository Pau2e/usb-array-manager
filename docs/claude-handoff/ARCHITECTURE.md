# Architecture and development history

USB Array Manager is a Windows desktop tool for identifying four removable USB devices, assessing them, planning a layout, and deploying or recovering an explicitly authorized Storage Spaces array. A physical USB hosts an NTFS filesystem containing one dynamic production VHDX. Windows exposes an attached image as a File Backed Virtual disk eligible for the pool. The pool's virtual disk contains a GPT partition and the final NTFS volume. Users place files on that final volume. The four host letters expose the backing files. Allocation of a dynamic VHDX can outlive deletion of files inside NTFS.

## Follow one request through the code

Paths in this table are under `src/usb_array_manager/`. The packaged sources are sufficient to follow them offline.

| Boundary | Read first | Responsibility |
|---|---|---|
| Desktop and command entry | `app.py`, `ui/main_window.py`, `__main__.py`, `diagnostics.py` | Qt startup, shared worker/busy state, USB detector CLI, read-only JSON CLI. UI dialogs collect approval. Services enforce it. |
| Inventory and slot assignment | `services/windows_cim.py`, `models/storage_device.py`, `services/physical_identity.py`, `services/slot_store.py` | Windows disk/volume/device relationships and durable logical slots. Projection of an unplugged member never makes it a live target. |
| Evaluation | `services/benchmark.py`, `services/raid10_planner.py`, `services/raid10_failure_simulator.py`, `services/raid_backend.py` | Device measurements, pairing and simulated failures, direct Storage Spaces vs file-backed capability. Planner results do not authorize deployment. |
| Probe and host preparation | `services/vhdx_probe.py`, `services/vhdx_together.py`, `services/probe_cleanup.py`, `services/host_preparation.py` | Temporary 8192 MiB capability tests, four-member validation, cleanup gates, physical/NTFS preflight and separately authorized one-host preparation. Never confuse probe leftovers with production files. |
| Production files | `services/production_planning.py`, `services/production_vhdx.py`, `services/production_windows.py`, `services/vhdx_write_target.py` | Capacity review, exclusive owned file creation, native handle/file proof, verification, persistent manifest. A discovered file and a fresh verified session have different meanings. |
| Storage Spaces deployment | `services/storage_layout.py`, `services/storage_deployment.py`, `services/storage_deployment_windows.py`, `services/deployment_finalization.py` | Exact four-member plan, provider bounds, intent before each command, live postconditions through final NTFS and I/O. Historical names such as `mirror_id` and `MIRROR_CREATED` also carry a Simple disk. Read the persisted geometry. |
| Completed-array recovery | `services/array_recovery.py`, `services/recovery_continuation.py`, `services/recovery_volume_access.py`, `services/recovery_completion.py`, `services/array_log_recovery.py`, `ui/array_recovery.py` | Reconcile the current generation, review only a proven next step, bind approval to observation, dispatch once and inspect afterward. Earlier `deployment_attachments.py` and `deployment_attachment_resume.py` handle stages of incomplete deployment. |
| Change layout | `services/storage_mode_change.py`, `services/storage_mode_change_windows.py`, `services/mode_change_receipts.py`, `services/mode_change_reconciliation.py`, `ui/storage_mode_change.py` | Separate destructive workflow for an existing array. Review verifies old identities, backup acknowledgement, locks and source hashes. Replacement retires the old volume, retains the exact pool and members, creates a new generation and verifies it. |
| Durability and audit | `services/state_file.py`, `services/mutation_receipts.py`, `services/application_logging.py`, `services/structured_events.py`, `services/runtime_diagnostics.py` | Per-document revisions, writer exclusion, intent and terminal receipts, correlated evidence, read-only diagnostic views. |

Two fixed-provisioning profiles exist. Mirror uses two columns and two copies (RAID10-like). Simple uses four columns and one copy (RAID0-like). A new-array selection changes a proposed plan. An existing array requires a separate erase review. Simple provides no member redundancy. A mirror provides redundancy within the demonstrated live configuration. Neither profile supplies a versioned backup.

## Why the current branches look this way

| Checkpoint | Decision still relevant |
|---|---|
| v0.7.5.3 legacy handoff and v0.8.1 `bf4153f` | Slot identity, measurement and four-member VHDX validation came before production deployment. The old handoff under the original checkout’s ignored `outputs` describes that baseline. |
| v0.8.2 `20e32c9`, v0.8.3 `b3ad628` | Structured diagnostics and permanent events. Production file inspection and session verification are distinct. |
| v0.8.4 `89d30b2` through `76109ee` | Real provider limits forced a separately approved 48 GiB mirror plan. Recovery of the original members, interrupted stages and final NTFS verification were distinct operations. |
| v0.8.5 `1f1a102`, `06c07ed`, `da0e2ee`, `1f19653`, `49b05ca`, `e2dd9c5` | Completed-array restart recovery, navigation-loop fix, partial continuation, volume access, transaction-log recovery and one read-only follow-up after actions. |
| `b754af0`, `9ccaa4b` | A selectable Simple profile for new deployments, followed by a separate human-confirmed change workflow for an existing volume. |
| `5fadf0d`, `7f2e4d6`, `8c64e50` | Compatibility with native SHA-256 encoding, pooled-member mapping, locked-volume proof and narrowly scoped PC-only reconciliation of a stopped initial removal. |
| `0418071`, `36877ec` | The 18 November handoff (documentation only), then GUI recovery of a verified reattachment interrupted by the final inventory timeout after a reboot, with one read-only recheck and no creation of storage objects. |

Read [the v0.8.5 report](../v0.8.5-report.md) by section and date. Its final implementation snapshot precedes the subsequent successful real layout change. Earlier [v0.8.2](../v0.8.2-report.md), [v0.8.3](../v0.8.3-report.md) and [v0.8.4](../v0.8.4-report.md) reports preserve the rationale for diagnostics, ownership and deployment. The chronological [project state](../../PROJECT_STATE.md) also contains superseded “next” milestones.
