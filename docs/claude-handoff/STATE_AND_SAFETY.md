# Persistence, identity and authorization

## Ownership chain

Every mutating operation has to re-establish the chain it relies on. **Recovery means rediscover and reattach the exact existing array. Never recreate it.** Missing, conflicting, ambiguous or stale evidence must **FAIL CLOSED → RECOVERY REQUIRED**, or the appropriate stricter blocker.

1. Reconcile each logical slot to exactly one live physical USB. Use `physical_identity.py` and the existing slot policy. Strong candidates include storage UniqueId, container GUID, USB device instance and PnP instance. Retain full values, corroborating serial/model/capacity and conflict handling. Two same-model sticks, a disk number, a letter or a display name cannot establish ownership.
2. Revalidate the original host layout, capacity, NTFS Volume GUID and protected-disk exclusions. Resolve the recorded path on that volume. Pin and prove the owned NTFS file with persistent file key and recorded ownership evidence. Verify the stable native `VHDX_VIRTUAL_DISK_ID`, type and logical bytes. An alias must resolve to the same file. A matching filename, expected size or a similar image does not suffice.
3. For attached images, query the native virtual disk physical path, corroborate Windows image/physical-device relationships and prove the exact File Backed Virtual UniqueId. DeviceId, ObjectId and disk number observed on this boot are relationship evidence. Re-query after every attach. An already attached image does not confer ownership of the handle needed to detach it.
4. Reconcile the storage subsystem, exact pool ID and member set, virtual disk ID and geometry, Spaces disk, GPT partition GUID, final NTFS Volume GUID, health and access. Preserve unrelated pools. Retain an already-valid changed letter. Restoring a missing preferred letter requires separate approval and a fresh proof the letter is free.
5. Bind any change to the reviewed generation, boot, identity snapshot, state revisions and operation-specific proofs. Persist intent before dispatch, verify postconditions afterward, and require a matching terminal receipt. Revalidation failure or a crash can leave an uncertain outcome. An earlier successful generation cannot declare a later one complete.

## PC records on the original Windows account

Observed root was `C:\Users\nawin\Documents\USBArrayManager`. This version builds the default state and log paths from the account home plus the literal Documents directory. For a diagnostic session, use the paths returned in its JSON envelope. These are local machine records. Keep them together with their history and local evidence. Never seed a new production environment by transcribing the IDs in this handoff.

| File or directory | Role |
|---|---|
| `slots.json`, `raid10_plan.json`, `benchmark_results.json` | Physical-slot bindings, saved pairing/plan and measurements. |
| `host_preparation.json` | Host preparation and temporary validation/cleanup evidence. Unresolved leftovers can block later work. |
| `production_vhdx.json` | Generation, producer/verification versions, prior manifest digest and per-slot role, host identity, stable file path, owned file details, image ID, logical bytes, virtual identity and detach evidence. |
| `storage_deployment.json` | Current authorized plan, stage and pending intent, member proof, observed topology, object IDs, final postconditions, operation/session/Git revision and archived predecessor generation. |
| `array_recovery.json` | Recovery progress for the current completed-array generation. A null current recovery is valid after retirement if the deployment and journal verify. |
| `vhdx_log_recovery.json`, `array_vhdx_logs.json`, `backups\` | Earlier source-log marker, completed-array per-operation evidence, and separately held local reference/trial copies. Preserve lineage and actual backup files. These are distinct from user-data backups. |
| `mutation_operations.json` | Durable journal keyed by operation ID. Original intent, authorizing proof, command, result, exception and terminal evidence. Summary validates later resolutions. |
| `logs\`, `diagnostics\` | Session text/JSONL/crash logs and saved point-in-time inspections. See [the runbook](OPERATIONS.md). |

`state_file.py` uses revision-checked atomic commits and writer exclusion for PC documents. Read-only observation captures each document once. Several documents read in succession do not form a system-wide transaction. A stale plan must be reviewed again. Never reset the journal, hand-edit a deployment to COMPLETE, delete lock files as a recovery technique, normalize old receipts or mark an interrupted command successful from its absence in Windows.

## Windows behavior that drove safety decisions

- The tested removable USBs could host files even though direct Storage Spaces rejected removable members. The file-backed route adds two identity boundaries, host-to-file and image-to-provider member. Temporary 8192 MiB probe success alone cannot establish a production member's identity or long-term reliability.
- After reboot an original VHDX can be detached, its pool can be absent or partially rediscovered, and provider records for missing members may remain. Historical tombstones cannot prove current attachments. Known mirror-specific suspended jobs are handled only by tightly scoped continuation. Simple cannot borrow a mirror-repair exception. Unknown jobs, a disappearing pool or overlapping foreign members stop work.
- `Get-DiskImage | Get-Disk` can fail for a healthy pooled member with “No MSFT_Disk objects ... Number”. Use the established pinned native-image-to-PhysicalDisk mapping. Do not search for a substitute disk number.
- Windows error 5 during a read-only VHDX open has multiple possible causes. On the old array, valid selected VHDX headers with nonzero log GUIDs coincided with access denial after reboot. The read-only path may report eligibility for log review. It must never retry writable. A separately approved source replay changes metadata and requires all four owned originals, verified local references and successful disposable trials.
- The exact final volume may disappear from `Get-Volume` while exclusively locked and dismounted during an approved layout change. Only the exact-held-native-handle guard accepts a missing row, with original disk/partition/member proof intact. A visible conflict blocks. Ordinary read-only preflight still requires the original healthy volume.
- Native SHA-256 proof historically arrived as canonical Base64. Accepted representations must correspond to the expected 32-byte digest. Do not rewrite old receipts, widen parsing to arbitrary strings, or use file hashes as substitutes for current storage identity.
- A requested size may exceed the provider's supported bounds for the selected resiliency. The original 50 GiB mirror request failed. A human separately approved 48 GiB. Check actual geometry after creation. Never silently downsize, change resiliency, steal a letter, clear a physical USB, or retry erasure.

**Keep mutation domains separate.** Normal recovery issues zero pool/mirror creation commands. Host formatting, production image operations, log replay, volume-access restoration and destructive layout replacement each have their own review. No automatic member replacement, rebuild, filesystem repair, destructive startup action or rollback by deleting a production file. Acknowledging a stopped initial layout change updates PC evidence only after proving the exact old healthy array. Replacing that volume later requires a fresh erase review.
