from html import escape

from PySide6.QtWidgets import QLabel, QPlainTextEdit, QTabWidget, QTextBrowser, QVBoxLayout, QWidget

from usb_array_manager.services.production_planning import ProductionPlan, VHDX_OVERHEAD, gib


def _mapping(value):
    return value if isinstance(value, dict) else {}


class ProductionReadinessTab(QWidget):
    """Presentation only; the backend owns validation evidence and sizing."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.status = QLabel("Production prerequisites: BLOCKED — Production deployment: PREVIEW ONLY")
        self.details = QTextBrowser()
        self.details.setOpenExternalLinks(False)
        self.commands = QPlainTextEdit()
        self.commands.setReadOnly(True)
        self.commands.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.tabs = QTabWidget()
        self.tabs.addTab(self.details, "Readiness / layout")
        self.tabs.addTab(self.commands, "Commands / startup preview")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addWidget(self.status)
        layout.addWidget(self.tabs, 1)

    def set_plan(self, plan: ProductionPlan) -> None:
        self.tabs.setTabText(1, "Commands / startup preview")
        prerequisite_state = "BLOCKED" if any(c.status == "BLOCKED" for c in plan.checks) else "READY"
        self.status.setText(f"Production prerequisites: {prerequisite_state} — Production deployment: PREVIEW ONLY")
        color = "#b00020" if plan.status == "BLOCKED" else "#9a6700" if plan.status == "WARNING" else "#137333"
        self.status.setStyleSheet(f"color: {color}; font-weight: 700;")
        sections = ["<h3>Production readiness</h3><table cellpadding='4' width='100%'>"]
        needs_migration = any(not member.filesystem_ready for member in plan.members)
        sizing_note = (
            "PRE-FORMAT ESTIMATE; recalculate after migration"
            if needs_migration else "estimate; revalidate before creation"
        )
        for check in plan.checks:
            sections.append(f"<tr><td>{escape(check.name)}</td><td><b>{escape(check.status)}</b></td>"
                            f"<td>{escape(check.detail)}</td></tr>")
        sections.append("</table><h3>Host filesystem / deterministic file layout</h3>")
        sections.append("<table cellpadding='4' width='100%'><tr><th>Slot</th><th>Current filesystem</th>"
                        "<th>Host capacity</th><th>Free</th><th>Compatible</th></tr>")
        for member in plan.members:
            volume = member.volume
            sections.append(f"<tr><td>{member.slot}</td><td>{escape(volume.filesystem or 'Unknown') if volume else 'Unknown'}</td>"
                            f"<td>{gib(volume.capacity_bytes) if volume else 'Unknown'}</td>"
                            f"<td>{gib(volume.free_bytes) if volume else 'Unknown'}</td>"
                            f"<td>{'READY' if member.filesystem_ready else 'BLOCKED'}</td></tr>")
        sections.append("</table>")
        for member in plan.members:
            sections.append(f"<p><b>Slot {member.slot}</b> — current drive letter {escape(member.letter)}<br>"
                            f"Persistent host volume (authoritative, not the drive letter): {escape(member.volume.identity or 'Unknown') if member.path and member.volume else 'Unproven'}<br>"
                            f"Planned file: {escape(member.path or 'BLOCKED — unproven volume identity')}<br>"
                            f"Logical size: {gib(plan.logical_bytes)} — Dynamically expanding ({sizing_note})<br>"
                            f"Required action: {escape(member.action)}</p>")
        sections.append("<h3>Capacity chain — estimates, not allocation guarantees</h3>"
                        "<p>After FAT32 → NTFS migration, rediscover Volume GUIDs and recalculate capacity, "
                        "free space, reserves and VHDX sizes. Never reuse pre-format sizing blindly.</p>"
                        f"<p>Raw physical USB: {gib(plan.physical_bytes)}<br>"
                        f"→ Host reserve: {gib(plan.reserve_bytes)} per host (plus {gib(VHDX_OVERHEAD)} VHDX / filesystem overhead allowance each)<br>"
                        f"→ Four VHDXs: 4 × {gib(plan.logical_bytes)}<br>"
                        f"→ Storage Spaces raw virtual: {gib(plan.virtual_raw_bytes)}<br>"
                        f"→ Two-way mirrored theoretical: {gib(plan.mirrored_bytes)}<br>"
                        f"→ Approximate formatted usable: {gib(plan.formatted_bytes)} "
                        "(1% pool/allocation margin, then 1% NTFS allowance; actual capacity may differ).</p>"
                        "<p>Two-way mirror / RAID10-like layout is not true RAID10. "
                        "Storage Spaces controls placement; saved mirror pairs are not enforced. "
                        "One member failure is guaranteed tolerable; two are not guaranteed. "
                        "Final filesystem: NTFS. Mount point: not configured.</p>")
        self.details.setHtml("".join(sections))
        self.commands.setPlainText(plan.preview)

    def set_recorded_deployment(self, recorded, status, stage, *, blockers=()):
        """Display historical evidence without inferring current storage readiness."""
        self.status.setText(f"{status} — recorded stage {stage}; live review required")
        self.status.setStyleSheet("color: #9a6700; font-weight: 700;")
        self.tabs.setTabText(1, "Deployment steps / startup status")
        data = _mapping(recorded)
        plan = _mapping(data.get("authorized"))
        ids = _mapping(data.get("identities"))
        members = _mapping(plan.get("members"))
        geometry = _mapping(plan.get("geometry"))
        observed = _mapping(data.get("observed"))
        mirror = _mapping(observed.get("mirror"))
        size = plan.get("size")
        summary = [
            f"{status} — last verified stage {stage}",
            "Recorded evidence only. Current ownership, health and readiness require deployment inspection/review.",
            f"Pending stage: {data.get('pending_stage') or 'None recorded'}",
            f"Recorded pool ID: {ids.get('pool_id') or 'Unavailable'}",
            f"Recorded mirror ID: {ids.get('mirror_id') or 'Not recorded'}",
            (f"Requested layout: {geometry.get('resiliency', 'Unknown')}; "
             f"{geometry.get('copies', 'Unknown')} data copies; {geometry.get('columns', 'Unknown')} columns; "
             f"{geometry.get('provisioning', 'Unknown')}; {gib(size) if type(size) is int else 'Unknown'}"),
            (f"Recorded actual mirror geometry: {mirror.get('resiliency')}; "
             f"{mirror.get('copies')} data copies; {mirror.get('columns')} columns; {mirror.get('provisioning')}"
             if mirror else "Actual mirror geometry: NOT YET VERIFIED in the recorded evidence."),
            "Legacy temporary probes and host/production changes are locked to protect existing deployment members.",
        ]
        if not recorded:
            summary.append("Deployment evidence unavailable. Human review required; no member ownership is inferred.")
        summary.extend("Review required: " + str(value) for value in blockers if value)
        if data.get("exception"):
            summary.append("Recorded interruption: " + str(data["exception"]))
        sections = ["<h3>Recorded deployment</h3><p>" + "<br>".join(escape(line) for line in summary) + "</p>",
                    "<h3>Recorded production members — not a fresh identity proof</h3>"]
        for slot, member in sorted(members.items()):
            member = _mapping(member)
            host = _mapping(member.get("host_key"))
            virtual = _mapping(member.get("virtual_identity"))
            lines = [f"Slot {slot}: host serial {host.get('serial', 'Unavailable')}",
                     f"Host Volume GUID: {member.get('host_volume')}",
                     f"VHDX: {member.get('path')}",
                     f"VHDX ID: {member.get('expected_image_id')}",
                     f"Storage UniqueId: {virtual.get('physical_unique_id')}",
                     "Current CanPool and attachment state are not inferred from these records."]
            sections.append("<p>" + "<br>".join(escape(line) for line in lines) + "</p>")
        self.details.setHtml("".join(sections))
        self.commands.setPlainText("\n".join(summary + [
            "", "Next action: Open Storage Spaces deployment, then Inspect deployment state (read-only).",
            "Review continuation from verified existing pool is available only when its evidence is eligible.",
            "At POOL_CREATED the remaining stages are mirror creation, GPT initialization, partition creation, NTFS format and I/O verification.",
            "Real storage changes require a fresh exact plan and typed human confirmation.",
            "Automatic startup attachment and reboot recovery are not implemented; manual same-boot reattachment requires separate confirmation.",
        ]))
