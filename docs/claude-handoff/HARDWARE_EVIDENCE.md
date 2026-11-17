# Real hardware evidence • 18 November 2026

**Current at 06:01 Bangkok (23:01 UTC on 17 November).** The production read-only recovery diagnostic returned **RECOVERED**, all four slots USB PRESENT / VHDX PRESENT / ATTACHED / identity PROVEN, no blockers. The journal diagnostic returned **CLEAR**, zero pending. A separate read-only Windows query reported the healthy Simple virtual disk, healthy pool and healthy NTFS M: with the identifiers below. These are point-in-time observations. A new host, Windows boot, connection change or different generation needs a fresh inspection.

## Current generation

| Object | Value |
|---|---|
| Deployment family | ID 0030b087e15142f8b2aa8fcf0622ca7b |
| Existing pool | USBArray-0030b087e15142f8b2aa8fcf0622ca7b, GUID {50567dff-fe6c-4ee9-8d13-700a63e8a67d} |
| Virtual disk | USBStripe-0030b087e15142f8b2aa8fcf0622ca7b, UniqueId 66135477223C23439EBC56FCAC7DDAAE |
| Verified geometry | Simple, 1 copy, 4 columns, Fixed, 103079215104 bytes (96 GiB). Recorded interleave 262144 bytes. |
| Final volume | USBArray, NTFS, M: at inspection, 103061385216 bytes. Volume GUID b911373f-bbb0-4c97-9cf7-fbaeb49d330e. The partition GUID recorded on this host has the same value. |
| Production files | Four existing 27917287424-byte logical VHDXs (26 GiB each). The production manifest reports READY. |
| Terminal evidence | COMPLETE / FINAL_VERIFIED, no pending stage, io_verified=true. New volume generation archived the previous deployment and recovery. Current array_recovery.json has recovery=null. |
| Boot reported by inspection | 2026-11-16T13:40:43.5000000Z, earlier than creation of the Simple generation. |

| Slot | Owned VHDX native ID | File Backed Virtual physical UniqueId at deployment |
|---|---|---|
| 1 | a7b73b73-5f5b-47de-b368-1c65523d1255 | 60022480733BB7A75B5F1C65523D1255 |
| 2 | 84a6d552-0ef7-45e8-9a75-ba17d8913859 | 6002248052D5A684F70EBA17D8913859 |
| 3 | 55283570-e979-4bed-b16e-ede31915e139 | 600224807035285579E9EDE31915E139 |
| 4 | 08efcd5e-3f80-43fa-8824-67c6534c88db | 600224805ECDEF08803F67C6534C88DB |

The identifiers let a maintainer compare a diagnostic with this snapshot. Resolve paths, physical USB identity and file ownership through the application on the original host. Copying the table cannot authorize an operation.

## Evidence chain

- **Historical mirror, 16 November.** The archived generation used the same pool, virtual disk ID 3803DC245C7A0044946D152EF6BA4569 and NTFS Volume GUID b96540bb-98ba-466b-9c67-44ea2778fc40. The saved diagnostic v085-restored-access-live-acceptance-2026-11-16.json records a matching SHA-256 for a 511305347-byte test file, d6d4134333d321dbd1e150749d7dcf5376275d0b0535862e86178ba2c15019df. This establishes recovery of that file on the old volume. A later erase and layout change created a different volume.
- **Stopped change, 17 November.** Operation 95f7521d87614d6388d77c05c41ca642 stopped at the original removal intent. The contemporary report's “26 operations, one pending” belongs to this point.
- **Reconciled and changed, 18 November local time.** Separate PC-record reconciliation f9bb6f4d4e72443ea2fc723b726a77f7 succeeded at 03:14:43. New authorized change a3124b21bfa049a694f3814d6c2b2dd6 succeeded at 03:25:01. Its session was b46af71e9efe4c37bbf8d11875cfcebb on revision 8c64e50. Events record removal of the old volume, retention of the same four-member pool, verified replacement stages and final I/O. The mode-change receipt validator accepted its archived source chain during this handoff.
- **Post-change live inspections.** The GUI session's permanent JSONL records RECOVERED at 03:25:34 and 03:27:50. The independent handoff recovery command used operation 19ba34740fe9451f883a742d7387fc40, session 9a91e3cbc2c244018e9b2c88a6d8eb1d. The operations check used b8aba8ded33a4de0988efa328e511869, session 0fd4c44d1dc741d8b07900bb53cd1952. There were 28 raw receipts (15 SUCCEEDED and 13 historical NEEDS_REVIEW). The validated pending list is empty. Preserve those historical records.

**Unverified on this Simple generation:** data-file hash across a subsequent reboot, all-detached recovery after that reboot, cold unplug/reconnect, loss of a member under load, and any speed limit attributable to a specific USB controller. The native deployment I/O proof covers a 64 KiB test pattern. It cannot establish integrity of user data across a later restart. No storage operation or hardware fault was induced to prepare this handoff.
