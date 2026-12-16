"""Live recovery diagnostics use disposable state and mocked Windows calls only."""

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_array_recovery as recovery
import test_storage_deployment as deployment
from test_deployment_continuation import stop_after_verified_pool

from usb_array_manager.services.probe_cleanup import ProbeCleanupGate
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.runtime_diagnostics import RuntimeDiagnostics
from usb_array_manager.services.state_file import StateFile
from usb_array_manager.services.storage_deployment_windows import WindowsDeploymentRunner


def diagnostic_app(fixture):
    domain = fixture.domain
    app = RuntimeDiagnostics(domain.root)
    app.slots = domain.slots
    app.preparation = domain.preparation
    app.cleanup_gate = ProbeCleanupGate(domain.preparation.store)
    app.production = domain.service
    app.manifest = domain.manifest
    app.deployment = fixture.service
    return app


class RecoveryDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.fixture = recovery.ArrayRecoveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.domain = self.fixture.fixture.domain
        self.runner = self.fixture.runner
        self.app = diagnostic_app(self.fixture.fixture)
        self.detection = self.enterContext(patch(
            'usb_array_manager.services.runtime_diagnostics.detect_usb_storage_devices',
            side_effect=lambda: self.domain.devices,
        ))
        self.install_native_identity_queries()

    def install_native_identity_queries(self):
        """Exercise the actual strict/rediscovery adapter branches without Windows I/O."""
        original = self.fixture.d['member_proof']
        members = self.fixture.d['authorized']['members']
        self.physical = [dict(
            id=original[slot]['physical_unique_id'], object_id='current-object-' + slot,
            device_id=str(100 + int(slot)), bus='File Backed Virtual', health='Healthy',
            size=member['logical_bytes'], can_pool=False,
        ) for slot, member in members.items()]
        handles = {member['path']: int(slot) for slot, member in members.items()}
        native = object.__new__(WindowsDeploymentRunner)
        native._query = lambda query: copy.deepcopy(self.physical)
        native.assert_owned = self.runner.native.assert_owned
        native.is_attached = lambda path: path in self.runner.native.attached
        native._open_image = lambda path, **kwargs: handles[path]

        def physical_path(handle, length, buffer):
            buffer.value = r'\\.\PhysicalDrive' + str(100 + handle)
            return 0

        native.virtual = SimpleNamespace(GetVirtualDiskPhysicalPath=physical_path)
        native.kernel = SimpleNamespace(CloseHandle=lambda handle: None)
        native._check = lambda code, message: None
        self.runner.prove_images = native.prove_images
        self.runner.rediscover_attachment = native.rediscover_attachment
        self.runner.capture_attachment = native.rediscover_attachment
        self.runner._query = lambda query: []  # Preferred-letter occupancy query only.

    def documents(self):
        return {str(p.relative_to(self.domain.root)): p.read_bytes()
                for p in self.domain.root.rglob('*') if p.is_file()}

    def observations(self):
        before = self.documents()
        mutations = list(self.runner.mutations)
        with patch.object(StateFile, 'commit', side_effect=AssertionError('Diagnostics must not commit state')):
            current = self.app.run('recovery')
            backend = self.app.run('backend')
            summary = self.app.run('summary')
        self.assertEqual(self.documents(), before)
        self.assertEqual(self.runner.mutations, mutations)
        self.assertEqual(backend['recovery']['status'], current['status'])
        self.assertEqual(summary['backend']['recovery']['status'], current['status'])
        self.assertEqual(backend['source'], 'array_recovery_readonly')
        self.assertFalse(backend['current_session_four_member_proof'])
        self.assertFalse(summary['storage_mutation_authorized'])
        return current, backend, summary

    def assert_blocked(self, status):
        current, backend, summary = self.observations()
        self.assertEqual(current['status'], status)
        self.assertFalse(backend['current_array_proven'])
        self.assertEqual(backend['deployment']['status'], 'RECOVERY REQUIRED')
        self.assertEqual(summary['status'], 'BLOCKED')
        return current

    def test_completed_recovery_renumbering_uses_current_native_ids_without_rewriting_deployment(self):
        original = self.app.deployment.store.path.read_bytes()
        self.fixture.detached()
        result = self.fixture.service.recover(self.fixture.confirmation())
        self.assertEqual(result['status'], 'RECOVERED')
        # The old deployment inspector intentionally remains strict. Diagnostics
        # must use recovery rediscovery rather than its obsolete ObjectIds.
        self.assertEqual(self.app.deployment.inspect()['status'], 'RECOVERY REQUIRED')
        current, backend, summary = self.observations()
        self.assertEqual(current['status'], 'RECOVERED')
        self.assertEqual(current['member_proof']['1']['disk_number'], 101)
        self.assertEqual(current['member_proof']['1']['physical_object_id'], 'current-object-1')
        self.assertEqual(backend['deployment']['recorded']['member_proof']['1']['physical_object_id'], 'physical-object-1')
        self.assertTrue(backend['current_array_proven'])
        self.assertIn('recovery diagnostics', backend['production_gate']['reason'])
        self.assertEqual(backend['deployment']['status'], 'COMPLETE')
        self.assertEqual(summary['status'], 'READY')
        self.assertEqual(summary['operations']['status'], 'CLEAR')
        self.assertEqual(self.app.deployment.store.path.read_bytes(), original)
        self.assertEqual(self.runner.mutations[len(self.fixture.original_mutations):],
                         ['ATTACH_SLOT_' + str(slot) for slot in range(1, 5)])

    def test_detached_original_files_report_ready_to_reattach_without_ready_summary(self):
        self.fixture.detached()
        self.assert_blocked('READY TO REATTACH')

    def test_changed_volume_letter_preserves_current_access_and_ready_status(self):
        self.runner.change = lambda observation: dict(observation, volume=dict(observation['volume'], letter='Q'))
        current, backend, summary = self.observations()
        self.assertEqual(current['status'], 'RECOVERED')
        self.assertEqual(backend['deployment']['live']['volume']['letter'], 'Q')
        self.assertEqual(summary['status'], 'READY')

    def test_missing_physical_member_or_production_file_never_reports_ready(self):
        devices = self.domain.devices
        self.domain.devices = devices[:-1]
        self.assert_blocked('MEMBER MISSING')
        self.domain.devices = devices
        path = self.fixture.d['authorized']['members']['4']['path']
        self.runner.native.files.pop(path)
        self.assert_blocked('MEMBER MISSING')

    def test_incorrect_live_geometry_is_degraded_and_blocks_summary(self):
        self.runner.change = lambda observation: dict(observation, mirror=dict(observation['mirror'], columns=1))
        self.assert_blocked('DEGRADED')

    def test_missing_volume_letter_blocks_ready_even_when_existing_array_is_healthy(self):
        self.runner.change = lambda observation: dict(observation, volume=dict(observation['volume'], letter=''))
        current = self.assert_blocked('ACCESS REQUIRED')
        self.assertTrue(current['access_ready'])

    def test_occupied_preferred_letter_after_interrupted_recovery_remains_blocked(self):
        self.fixture.detached()
        self.runner.change = lambda observation: dict(observation, volume=dict(observation['volume'], letter=''))
        with self.assertRaisesRegex(ProductionError, 'no drive letter'):
            self.fixture.service.recover(self.fixture.confirmation())

        def unavailable_access(runner, plan, recorded, *, live=None):
            return dict(preferred_letter='Z', current_letter='', target_letter='Z',
                        letter_occupant=['foreign-volume'], available=False, live=live)

        with patch('usb_array_manager.services.recovery_volume_access.access_snapshot', side_effect=unavailable_access):
            current = self.assert_blocked('RECOVERY REQUIRED')
        self.assertFalse(current.get('access_ready', False))
        self.assertIn('occupied', current['access_blocker'])

    def test_untrusted_original_receipt_or_recovery_state_cannot_inherit_complete_status(self):
        journal = self.fixture.fixture.journal
        data = journal.load()
        operation = self.fixture.d['operation_id']
        original = copy.deepcopy(data['operations'][operation]['postcondition'])
        data['operations'][operation]['postcondition']['updated_at'] = 'tampered deployment receipt'
        StateFile(journal.path).commit(data)
        self.assert_blocked('RECOVERY REQUIRED')
        data = journal.load()
        data['operations'][operation]['postcondition'] = original
        StateFile(journal.path).commit(data)
        self.fixture.service.path.write_text('{"schema_version":99,"recovery":null}', encoding='utf-8')
        self.assert_blocked('RECOVERY REQUIRED')


class IncompleteDeploymentDiagnosticTests(unittest.TestCase):
    def test_incomplete_v084_pool_retains_legacy_observation_and_no_recovery_dispatch(self):
        fixture = deployment.StorageDeploymentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        stop_after_verified_pool(fixture.service)
        app = diagnostic_app(fixture)
        before = {p.name: p.read_bytes() for p in fixture.domain.root.iterdir() if p.is_file()}
        mutations = list(fixture.runner.mutations)
        with (
            patch('usb_array_manager.services.runtime_diagnostics.detect_usb_storage_devices', return_value=fixture.domain.devices),
            patch('usb_array_manager.services.array_recovery.ArrayRecoveryService.inspect', side_effect=AssertionError('Incomplete deployment cannot use recovery')),
            patch.object(StateFile, 'commit', side_effect=AssertionError('Diagnostics must not commit state')),
        ):
            backend = app.run('backend')
            summary = app.run('summary')
        self.assertEqual(backend['source'], 'storage_deployment_readonly')
        self.assertNotIn('recovery', backend)
        self.assertEqual(backend['deployment']['status'], 'RECOVERY REQUIRED')
        self.assertEqual(backend['deployment']['recorded']['stage'], 'POOL_CREATED')
        self.assertEqual(summary['status'], 'BLOCKED')
        self.assertEqual(before, {p.name: p.read_bytes() for p in fixture.domain.root.iterdir() if p.is_file()})
        self.assertEqual(fixture.runner.mutations, mutations)
