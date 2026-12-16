# USB Array Manager • maintainer handoff

> **Update, 15 December 2026.** The guide below is the dated 18 November handoff; its facts were true then. Since then:
>
> - The active checkout is `H:\UsbArray\USB_Array_Manager`. An older checkout still exists at `C:\Users\nawin\Documents\Codex\01_Projects\USB_Array_Manager`; do not develop there.
> - The implementation checkpoint on `development/v0.8.5` is `36877ec4a2d144b8893bac5b819fc83d45304b55`, the 24 November recovery fix for a reattachment interrupted by the final inventory timeout. Its parent is the handoff commit `0418071`.
> - The Documents log path is a junction to `H:\UsbArray\logs`. Live state JSON and receipts remain under `C:\Users\nawin\Documents\USBArrayManager`.
> - The last recorded inspection, on 25 November, found the journal CLEAR with 43 receipts and zero pending, all four original VHDXs detached, M: not exposed, and the status READY TO REATTACH. The live state since then is unknown. Run the read-only diagnostics first.
> - Daily reports are under `H:\UsbArray\reports\daily`.

**18 November 2026, Bangkok.** The implementation checkpoint on `development/v0.8.5` is `8c64e506c9b2b8aa4355e7deb08bf9a4b94b2abb`. The real array changed after the last implementation report. Its newest verified layout is **96 GiB Simple, four columns, one copy**. The 48 GiB mirror is the previous generation. The same pool and drive letter were used for both.

## Open the right checkout

The source checkout on the original PC is `C:\Users\nawin\Documents\Codex\01_Projects\USB_Array_Manager`. The session archive is a different directory. Local `main` and the last locally observed `origin/main` point to `bf4153f` (v0.8.1). The development branch has no configured upstream. The remote was not contacted for this handoff.

Send the ZIP intact so relative links and module paths survive transfer. The root README links to this guide. The ZIP also exposes the source and tests as ordinary files for offline reading. For development, extract the ZIP on a development disk and run these commands from its root.

```powershell
git clone -b development/v0.8.5 ./USB_Array_Manager.bundle USB_Array_Manager
git -C USB_Array_Manager rev-parse HEAD
git -C USB_Array_Manager rev-parse HEAD~1
git -C USB_Array_Manager status --short --branch
```

The bundle tip is a documentation-only handoff commit. Its parent (`HEAD~1` immediately after cloning) must match the full implementation revision above. The checkout includes the guides under `docs/claude-handoff`. A clone from a bundle may name the local bundle as its origin. Check remotes before any later publication. The portable package contains the versioned source, tests, schemas and reports. Production VHDXs, user files, installed dependencies, PC state, logs and local recovery backups stay on their originating machine. A clone alone cannot prove ownership of any real array.

## Read in this order

1. [Hardware and evidence](HARDWARE_EVIDENCE.md) identifies the two generations, exact objects and dated proof. Use this before interpreting screenshots or a green status.
2. [Architecture and code map](ARCHITECTURE.md) traces the four-member array, subsystem boundaries and checkpoints.
3. [State, identity and safety](STATE_AND_SAFETY.md) explains what authorizes an action, what survives restart and when to fail closed.
4. [Operator and diagnostics runbook](OPERATIONS.md) covers installation, permanent logs, read-only inspection and the human-reviewed recovery path.
5. [Validation and next work](VALIDATION_AND_NEXT.md) lists the test evidence, known gaps, first task and staged acceptance.
6. [Portable Claude context](CLAUDE_CONTEXT.md) is the short prompt for a session without repository access.

**First task for Claude:** establish a read-only baseline for the current Simple generation on the original host. Verify the terminal receipt, live four-member proof, exact pool, Simple disk and NTFS volume against the hardware sheet. Record the result and any privilege limitations. A portable-only session can verify the checkout and run the isolated tests. Live identity remains unknown there.

## Which evidence wins

Use the checked-out implementation and tests for behavior, including authorization, and the latest validated journal plus fresh native observations for live state. Signed-in Windows context and timestamps matter. A saved manifest proves what was recorded. A successful targeted I/O check proves only its own payload. The version reports and previous handoff are chronological background. This package adds no authorization to erase, attach, detach, format, replay, repair, reboot or test on production hardware.
