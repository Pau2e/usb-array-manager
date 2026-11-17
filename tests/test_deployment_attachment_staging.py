"""Staged rediscovery uses trusted provider tombstones only as observations."""

import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from usb_array_manager.services.deployment_attachment_staging import verify_staging_pool
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.production_windows import ps_quote
from usb_array_manager.services.storage_deployment import verify_observation
from usb_array_manager.services.storage_deployment_windows import WindowsDeploymentRunner


POOL_ID = "{50567dff-fe6c-4ee9-8d13-700a63e8a67d}"
SUBSYSTEM_ID = "{85c2846d-27e2-11eb-9e32-806e6f6e6963}:SS"
POOL_NAME = "USBArray-0030b087e15142f8b2aa8fcf0622ca7b"
SIZE = 27917287424
STORAGE_IDS = (
    "60022480733BB7A75B5F1C65523D1255", "6002248052D5A684F70EBA17D8913859",
    "600224807035285579E9EDE31915E139", "600224805ECDEF08803F67C6534C88DB",
)
PD_GUIDS = (
    "65843a71-d0bf-a207-f05e-88cc8a48bc6e", "6f6b952b-2377-1983-bf2c-fdc6ed210bc5",
    "4f4522d2-2b61-65c8-1f76-74bfec4f71ed", "cc254c36-cdb6-15f8-3245-31ec09fe5856",
)


def object_id(guid):
    return (r"{1}\\DESKTOP-IH2THCJ\root/Microsoft/Windows/Storage/Providers_v2" + "\\"
            'SPACES_PhysicalDisk.ObjectId="{85c2846d-27e2-11eb-9e32-806e6f6e6963}:PD:{'
            + guid + '}"')


def staging_fixture(attached=1):
    members, old, fresh, rows = {}, {}, {}, []
    for index, (storage_id, pd_guid) in enumerate(zip(STORAGE_IDS, PD_GUIDS), 1):
        slot = str(index)
        members[slot] = dict(logical_bytes=SIZE, virtual_identity=dict(physical_unique_id=storage_id))
        old[slot] = dict(physical_unique_id=storage_id, physical_object_id=object_id(pd_guid),
                         physical_device_id=str(index + 7))
        if index <= attached:
            fresh[slot] = dict(old[slot], physical_object_id=object_id(f"00000000-0000-0000-0000-{index:012d}"))
            rows.append(dict(id=storage_id, object_id=fresh[slot]["physical_object_id"],
                             device_id=fresh[slot]["physical_device_id"], bus="File Backed Virtual",
                             health="Healthy", operational=["OK"], size=SIZE))
        else:
            rows.append(dict(id="{" + pd_guid + "}", object_id=old[slot]["physical_object_id"],
                             device_id="", bus="File Backed Virtual", health="Warning",
                             operational=["Lost Communication"], size=SIZE))
    backend = dict(pool_name=POOL_NAME, subsystem_id=SUBSYSTEM_ID, members=members, other_pools=[],
                   geometry=dict(resiliency='Mirror', copies=2, columns=2, provisioning='Fixed'))
    plan = dict(backend_plan=backend, source=dict(pool_id=POOL_ID))
    d = dict(identities=dict(pool_id=POOL_ID), member_proof=old)
    observed = dict(id=POOL_ID, name=POOL_NAME, health="Healthy" if attached == 4 else "Unhealthy",
                    operational=["OK"] if attached == 4 else ["Read-only"],
                    read_only=False, primordial=False, subsystem_ids=[SUBSYSTEM_ID],
                    members=rows, virtual_ids=[])
    return plan, d, fresh, observed


class StagingPoolTests(unittest.TestCase):
    def test_real_slot_one_shape_and_each_subsequent_subset_are_observations_only(self):
        for count in range(1, 5):
            with self.subTest(attached=count):
                values = staging_fixture(count)
                before = copy.deepcopy(values)
                self.assertIsNone(verify_staging_pool(*values))
                self.assertEqual(values, before)

    def test_missing_rows_may_be_absent(self):
        values = staging_fixture()
        values[3]["members"] = values[3]["members"][:1]
        verify_staging_pool(*values)

    def test_canonical_provider_alias_is_distinct_from_real_storage_id(self):
        values = staging_fixture()
        values[3]["members"][1]["id"] = PD_GUIDS[1].upper()
        verify_staging_pool(*values)
        values[2]["1"]["physical_unique_id"] = "{" + PD_GUIDS[0] + "}"
        with self.assertRaises(ProductionError):
            verify_staging_pool(*values)

    def test_changed_missing_alias_full_object_or_attached_storage_id_fails(self):
        changes = (
            (1, "id", "{11111111-2222-3333-4444-555555555555}"),
            (1, "object_id", object_id(PD_GUIDS[1]).replace("DESKTOP-IH2THCJ", "OTHER-HOST")),
            (1, "object_id", PD_GUIDS[1]),
            (0, "id", "60022480FFFFFFFFFFFFFFFFFFFFFFFF"),
            (0, "id", "{" + PD_GUIDS[0] + "}"),
        )
        for index, field, value in changes:
            with self.subTest(index=index, field=field, value=value):
                values = staging_fixture()
                values[3]["members"][index][field] = value
                with self.assertRaises(ProductionError):
                    verify_staging_pool(*values)

    def test_foreign_duplicate_or_empty_rows_fail(self):
        for change in ("foreign", "duplicate", "empty_id", "empty_object", "same_object", "two_rows_one_slot"):
            with self.subTest(change=change):
                values = staging_fixture()
                rows = values[3]["members"]
                if change == "foreign":
                    rows[1]["id"] = "foreign"
                elif change == "duplicate":
                    rows[1] = copy.deepcopy(rows[0])
                elif change == "empty_id":
                    rows[1]["id"] = ""
                elif change == "empty_object":
                    rows[1]["object_id"] = ""
                elif change == "same_object":
                    rows[1]["object_id"] = rows[0]["object_id"]
                else:
                    rows[1]["id"] = STORAGE_IDS[1]
                with self.assertRaises(ProductionError):
                    verify_staging_pool(*values)

    def test_live_row_requires_fresh_exact_object_device_type_size_and_health(self):
        changes = dict(object_id=object_id(PD_GUIDS[0]), device_id="9", bus="USB", size=SIZE - 1,
                       health="Warning", operational=["Lost Communication"])
        for field, value in changes.items():
            with self.subTest(field=field):
                values = staging_fixture()
                values[3]["members"][0][field] = value
                with self.assertRaises(ProductionError):
                    verify_staging_pool(*values)

    def test_missing_row_requires_empty_device_and_exact_lost_communication_shape(self):
        changes = dict(device_id="9", bus="USB", size=SIZE - 1, health="Healthy",
                       operational=["Lost Communication", "OK"])
        for field, value in changes.items():
            with self.subTest(field=field):
                values = staging_fixture()
                values[3]["members"][1][field] = value
                with self.assertRaises(ProductionError):
                    verify_staging_pool(*values)

    def test_pool_identity_name_association_and_empty_state_are_required(self):
        changes = dict(id="foreign", name="other-name", subsystem_ids=["other-subsystem"],
                       virtual_ids=["new-virtual-disk"], primordial=True, read_only=True,
                       health="Unknown", operational=["Starting"])
        for field, value in changes.items():
            with self.subTest(field=field):
                values = staging_fixture()
                values[3][field] = value
                with self.assertRaises(ProductionError):
                    verify_staging_pool(*values)
        values = staging_fixture()
        values[3]["subsystem_ids"].append(SUBSYSTEM_ID)
        with self.assertRaises(ProductionError):
            verify_staging_pool(*values)

    def test_every_proven_slot_must_be_present_and_no_attached_slot_may_be_a_tombstone(self):
        values = staging_fixture(2)
        values[3]["members"].pop(0)
        with self.assertRaises(ProductionError):
            verify_staging_pool(*values)
        values = staging_fixture(4)
        values[3]["members"][3] = staging_fixture(1)[3]["members"][3]
        with self.assertRaises(ProductionError):
            verify_staging_pool(*values)

    def test_duplicate_fresh_addresses_and_alias_proof_are_rejected(self):
        for field in ("physical_object_id", "physical_device_id", "physical_unique_id"):
            with self.subTest(field=field):
                values = staging_fixture(2)
                values[2]["2"][field] = values[2]["1"][field]
                with self.assertRaises(ProductionError):
                    verify_staging_pool(*values)

    def test_final_verifier_still_rejects_tombstones_and_unhealthy_pool(self):
        for count in (1, 4):
            values = staging_fixture(count)
            plan, d, _, staged = values
            staged.update(health="Unhealthy", operational=["Read-only"])
            verify_staging_pool(*values)
            pool = dict(staged, subsystem_id=SUBSYSTEM_ID, member_ids=[row["id"] for row in staged["members"]])
            with self.subTest(attached=count), self.assertRaises(ProductionError):
                verify_observation(plan["backend_plan"], d, dict(pool=pool, other_pools=[]), "POOL_CREATED")

    def test_untrusted_shapes_fail_closed(self):
        for mutate in (
            lambda values: values[2].clear(),
            lambda values: values[2].update({"5": {}}),
            lambda values: values[3].update(health={}),
            lambda values: values[3].update(members=None),
            lambda values: values[3]["members"][0].update(size=True),
            lambda values: values[3]["members"][1].update(id="{" + PD_GUIDS[1].replace("-", "") + "}"),
        ):
            values = staging_fixture()
            mutate(values)
            with self.assertRaises(ProductionError):
                verify_staging_pool(*values)


class NativeStagingPoolTests(unittest.TestCase):
    def script(self):
        runner = object.__new__(WindowsDeploymentRunner)
        runner._query = Mock()
        runner.staging_pool(POOL_ID)
        self.assertEqual(runner._query.call_args.kwargs, {})
        return runner._query.call_args.args[0]

    def powershell(self, script):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "staging-test.ps1"
            path.write_text(script, encoding="utf-8-sig")
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(path)],
                capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
            )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return json.loads(result.stdout.decode("utf-8-sig"))

    def mocks(self, matching=1):
        values = staging_fixture()
        pool = values[3]
        native = dict(UniqueId=pool["id"], FriendlyName=pool["name"], HealthStatus=pool["health"],
                      OperationalStatus=pool["operational"], IsReadOnly=False, IsPrimordial=False)
        physical = [dict(UniqueId=row["id"], ObjectId=row["object_id"], DeviceId=row["device_id"],
                         BusType=row["bus"], HealthStatus=row["health"], OperationalStatus=row["operational"], Size=row["size"])
                    for row in pool["members"]]
        return ("$pools=ConvertFrom-Json " + ps_quote(json.dumps([native] * matching + [dict(native, UniqueId="foreign")]))
                + "\n$physical=ConvertFrom-Json " + ps_quote(json.dumps(physical)) + "\n" + r"""
function Get-StoragePool {$pools}
function Get-StorageSubSystem {
    param([Parameter(ValueFromPipeline=$true)]$InputObject)
    process {[pscustomobject]@{UniqueId='__SUBSYSTEM__'}}
}
function Get-PhysicalDisk {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {$physical}}
function Get-VirtualDisk {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {}}
""".replace("__SUBSYSTEM__", SUBSYSTEM_ID))

    def test_readonly_query_retains_full_provider_rows_and_exact_associations(self):
        result = self.powershell(self.mocks() + self.script())
        expected = staging_fixture()[3]
        expected["members"].sort(key=lambda row: row["object_id"].casefold())
        self.assertEqual(result, expected)
        verify_staging_pool(*staging_fixture()[:3], result)

    def test_absent_pool_returns_none_and_ambiguous_exact_id_fails_closed(self):
        self.assertIsNone(self.powershell(self.mocks(0) + self.script()))
        result = self.powershell(self.mocks(2) + "\ntry {& {" + self.script()
                                 + "\n}; throw 'Unexpected success'} catch {ConvertTo-Json -InputObject ([string]$_) -Compress}")
        self.assertIn("Ambiguous or absent: exact known staging pool", result)

    def test_empty_pool_id_never_dispatches(self):
        runner = object.__new__(WindowsDeploymentRunner)
        runner._query = Mock()
        for pool_id in (None, "", "  "):
            with self.subTest(pool_id=pool_id), self.assertRaises(ProductionError):
                runner.staging_pool(pool_id)
        runner._query.assert_not_called()
