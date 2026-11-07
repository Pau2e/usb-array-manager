"""Legacy recovery requires affirmative read-only evidence from both inventories."""

import json
import unittest
from unittest.mock import patch

from usb_array_manager.services import probe_recovery_windows as recovery


VOLUME = "\\\\?\\Volume{12345678-1234-1234-1234-123456789abc}\\"


class LoopbackAttachmentTests(unittest.TestCase):
    def query(self, callback):
        with patch.object(recovery, "_load_loopback_query", return_value=callback):
            return recovery.require_no_loopback_disks()

    def test_succeeds_on_explicit_first_nul_with_reported_padding(self):
        def empty(size, buffer):
            self.assertEqual(buffer[0], 0xA5A5)
            size._obj.value = 10
            buffer[0] = 0  # Windows leaves the rest of an empty result untouched.
            return 0

        self.assertIs(self.query(empty), True)

    def test_only_successful_completed_retry_can_prove_absence(self):
        calls = []

        def resized(size, buffer):
            calls.append(size._obj.value)
            if len(calls) == 1:
                size._obj.value += 64
                return 122
            self.assertEqual(buffer[0], 0xA5A5)
            buffer[0] = 0
            size._obj.value = 2
            return 0

        self.assertIs(self.query(resized), True)
        self.assertEqual(len(calls), 2)
        self.assertGreater(calls[1], calls[0])

    def test_errors_unwritten_nonempty_or_truncated_success_never_count(self):
        for status, used, first in [
            (5, 10, 0), (0, 10, None), (0, 10, ord("C")), (0, 0, 0),
            (0, 1, 0), (0, 3, 0), (0, 640, 0), (122, 7, 0),
            (122, 2, 0), (122, 2 * 1024 * 1024, 0),
        ]:
            with self.subTest(status=status, used=used, first=first):
                def result(size, buffer):
                    size._obj.value = used
                    if first is not None:
                        buffer[0] = first
                    return status

                with self.assertRaises(OSError):
                    self.query(result)

    def test_unstable_required_length_is_bounded(self):
        def growing(size, buffer):
            size._obj.value += 64
            return 122

        with self.assertRaisesRegex(OSError, "stabilize"):
            self.query(growing)


def inventory():
    disks = [
        dict(number=0, bus="NVMe", size=1000, uid="system-storage-id",
             object_id="disk-provider-system", boot=True, system=True),
        dict(number=3, bus="USB", size=500, uid="usb-storage-id",
             object_id="disk-provider-usb", boot=False, system=False),
    ]
    physical = [
        dict(number=str(row["number"]), bus=row["bus"], size=row["size"],
             uid=f"physical-id-{row['number']}", object_id=f"physical-object-{row['number']}")
        for row in disks
    ]
    return dict(volume=VOLUME, host_number=3, host_uid="usb-storage-id",
                host_object="disk-provider-usb", disks=disks, physical=physical)


class PhysicalInventoryTests(unittest.TestCase):
    def check(self, value):
        with patch.object(recovery.DiskPartVhdxRunner, "_run_powershell",
                          return_value=json.dumps(value)) as query:
            result = recovery.require_physical_inventory(VOLUME)
        script = query.call_args.args[0]
        self.assertIn("Get-Volume -FilePath $requestedVolume", script)
        self.assertIn("| Get-Partition -ErrorAction Stop", script)
        self.assertIn("| Get-Disk -ErrorAction Stop", script)
        self.assertIn("Get-PhysicalDisk -ErrorAction Stop", script)
        return result

    def test_both_complete_physical_views_and_exact_usb_host(self):
        self.assertEqual(self.check(inventory()), {"disks": 2, "physical": 2})

    def test_untrusted_volume_never_dispatches(self):
        with patch.object(recovery.DiskPartVhdxRunner, "_run_powershell") as query:
            for value in ("C:\\", VOLUME + "file", None):
                with self.assertRaises(OSError):
                    recovery.require_physical_inventory(value)
            query.assert_not_called()

    def test_unknown_or_virtual_bus_in_either_inventory_blocks(self):
        for group in ("disks", "physical"):
            for bus in ("File Backed Virtual", "Virtual", "Spaces", "Unknown", "", None):
                with self.subTest(group=group, bus=bus):
                    sample = inventory()
                    sample[group][0]["bus"] = bus
                    with self.assertRaises(OSError):
                        self.check(sample)

    def test_incomplete_duplicate_or_conflicting_inventory_blocks(self):
        for group in ("disks", "physical"):
            for change in (
                lambda rows: rows.clear(),
                lambda rows: rows.pop(),
                lambda rows: rows.append(rows[0].copy()),
                lambda rows: rows[0].update(uid=rows[1]["uid"]),
                lambda rows: rows[0].update(object_id=rows[1]["object_id"]),
                lambda rows: rows[0].update(uid="0x000000"),
                lambda rows: rows[0].update(uid="{Unknown}"),
                lambda rows: rows[0].pop("object_id"),
                lambda rows: rows[0].update(size=123),
                lambda rows: rows[0].update(number=None),
            ):
                with self.subTest(group=group, change=change):
                    sample = inventory()
                    change(sample[group])
                    with self.assertRaises(OSError):
                        self.check(sample)

    def test_current_volume_and_boot_associations_must_be_unambiguous(self):
        for change in (
            lambda data: data.update(host_number=True),
            lambda data: data.update(host_number=0),
            lambda data: data.update(host_uid="another"),
            lambda data: data.update(host_object="another"),
            lambda data: data.update(volume="foreign"),
            lambda data: data["disks"][0].update(boot=False),
            lambda data: data["disks"][0].update(system=False),
            lambda data: data["disks"][1].update(boot=True),
            lambda data: data["disks"][1].update(system=True),
            lambda data: data["disks"][1].update(boot=0),
        ):
            sample = inventory()
            change(sample)
            with self.assertRaises(OSError):
                self.check(sample)

    def test_provider_error_or_unreadable_payload_prevents_success(self):
        for response in ({"side_effect": RuntimeError("provider failed")}, {"return_value": "broken JSON"}):
            with patch.object(recovery.DiskPartVhdxRunner, "_run_powershell", **response):
                with self.assertRaises(OSError):
                    recovery.require_physical_inventory(VOLUME)


if __name__ == "__main__":
    unittest.main()
