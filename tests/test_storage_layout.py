"""New-array layout authorization uses disposable state and mocked storage only."""
import copy
import json
import unittest
from unittest.mock import patch

import test_storage_deployment as deployment
from test_simple_array_recovery import SimpleDeploymentRunner
from usb_array_manager.services.storage_deployment import (
    DeploymentConfirmation, DeploymentError, DeploymentReview, StorageDeploymentService, STAGES,
)
from usb_array_manager.services.storage_layout import MIRROR, SIMPLE, layout_for_mode, layout_for_plan


class StorageLayoutProfileTests(unittest.TestCase):
    def test_only_two_explicit_profiles_are_available(self):
        self.assertIs(layout_for_mode('Mirror'), MIRROR)
        self.assertIs(layout_for_mode('Simple'), SIMPLE)
        self.assertEqual(MIRROR.geometry, dict(resiliency='Mirror', copies=2, columns=2, provisioning='Fixed'))
        self.assertEqual(SIMPLE.geometry, dict(resiliency='Simple', copies=1, columns=4, provisioning='Fixed'))
        self.assertEqual(MIRROR.name_prefix, 'USBMirror-')
        self.assertEqual(SIMPLE.name_prefix, 'USBStripe-')
        for layout in (MIRROR, SIMPLE):
            self.assertIs(layout_for_plan(dict(geometry=layout.geometry)), layout)

    def test_unknown_mode_or_malformed_geometry_is_never_coerced(self):
        for mode in ('RAID0', 'Parity', 'mirror', '', True, 1, None, []):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                layout_for_mode(mode)
        bad = [None, {}, dict(SIMPLE.geometry, copies=True), dict(SIMPLE.geometry, copies=1.0),
               dict(SIMPLE.geometry, columns='4'), dict(SIMPLE.geometry, columns=2),
               dict(MIRROR.geometry, copies=1), dict(MIRROR.geometry, provisioning='Thin'),
               dict(MIRROR.geometry, extra='unknown'), dict(SIMPLE.geometry, resiliency='Parity')]
        for geometry in bad:
            with self.subTest(geometry=geometry), self.assertRaises(ValueError):
                layout_for_plan(dict(geometry=geometry))

    def test_geometry_property_does_not_share_mutable_authorization(self):
        geometry = SIMPLE.geometry
        geometry['copies'] = 2
        self.assertEqual(SIMPLE.geometry['copies'], 1)
        self.assertEqual(MIRROR.geometry['copies'], 2)

    def test_conservative_sizes_reserve_headroom_and_legacy_sizes_require_explicit_context(self):
        members = {str(s): dict(logical_bytes=26 * 1024**3) for s in range(1, 5)}
        self.assertEqual(MIRROR.conservative_size(members), 48 * 1024**3)
        self.assertEqual(SIMPLE.conservative_size(members), 96 * 1024**3)
        members['4']['logical_bytes'] = 25 * 1024**3
        self.assertEqual(MIRROR.conservative_size(members), 46 * 1024**3)
        self.assertEqual(SIMPLE.conservative_size(members), 92 * 1024**3)
        for layout in (MIRROR, SIMPLE):
            with self.assertRaises(ValueError):
                layout.conservative_size({k: v for k, v in members.items() if k != '4'})
            for size in (True, 0, layout.headroom):
                bad = dict(members, **{'4': dict(logical_bytes=size)})
                with self.subTest(layout=layout.resiliency, size=size), self.assertRaises(ValueError):
                    layout.conservative_size(bad)
        identifier = '12345678123442348234123456789012'
        historical = dict(
            deployment_id=identifier, pool_name='USBArray-' + identifier,
            mirror_name='USBMirror-' + identifier, label='USBArray', geometry=MIRROR.geometry,
            members={str(s): dict(logical_bytes=29 * 1024**3) for s in range(1, 5)},
            size=56 * 1024**3,
        )
        with self.assertRaises(DeploymentError):
            StorageDeploymentService._validate_plan(historical)
        StorageDeploymentService._validate_plan(historical, allow_legacy_size=True)
        StorageDeploymentService._validate_plan(dict(historical, size=54 * 1024**3))
        wrong_simple = dict(historical, geometry=SIMPLE.geometry, mirror_name='USBStripe-' + identifier,
                            size=112 * 1024**3)
        with self.assertRaises(DeploymentError):
            StorageDeploymentService._validate_plan(wrong_simple, allow_legacy_size=True)


class NewArrayLayoutDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.fixture = deployment.StorageDeploymentTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service = self.fixture.service
        self.runner = SimpleDeploymentRunner(self.fixture.domain.runner)
        self.service.runner_factory = lambda: self.runner

    def confirmation(self):
        review = self.service.review(mode='Simple')
        return DeploymentConfirmation(review, review.phrase)

    def state_bytes(self):
        return {p.name: p.read_bytes() for p in self.fixture.domain.root.glob('*.json')}

    def stop_after_verified_simple_pool(self):
        original = self.service._revalidate
        def stop(plan, runner, **kwargs):
            data = self.service.store.load()['deployment']
            if data and data['stage'] == 'POOL_CREATED':
                raise RuntimeError('Stopped after exact Simple pool verification')
            return original(plan, runner, **kwargs)
        confirmation = self.confirmation()
        with patch.object(self.service, '_revalidate', side_effect=stop), self.assertRaisesRegex(RuntimeError, 'Simple pool'):
            self.service.deploy(confirmation)
        return copy.deepcopy(self.service.store.load()['deployment'])

    def test_default_mirror_review_keeps_payload_and_phrase_with_conservative_new_size(self):
        review = self.service.review()
        plan = review.payload
        self.assertEqual(plan['geometry'], MIRROR.geometry)
        self.assertEqual(plan['size'], 54 * 1024**3)
        self.assertEqual(plan['mirror_name'], 'USBMirror-' + plan['deployment_id'])
        self.assertEqual(review.phrase, 'DEPLOY STORAGE MIRROR ' + plan['deployment_id'][:8].upper())
        self.assertNotIn('mode', plan)
        self.assertEqual(set(plan), {
            'deployment_id', 'pool_name', 'image_identity_kind', 'mirror_name', 'label', 'size',
            'geometry', 'manifest_digest', 'fingerprints', 'members', 'subsystem_id', 'other_pools', 'reviewed_at',
        })
        self.assertEqual(self.runner.mutations, [])
        self.assertFalse(self.service.store.path.exists())

    def test_simple_review_is_readonly_and_explicit_about_single_copy(self):
        before = self.state_bytes()
        files = copy.deepcopy(self.fixture.domain.runner.files)
        review = self.service.review(mode='Simple')
        plan = review.payload
        self.assertEqual(plan['geometry'], SIMPLE.geometry)
        self.assertEqual(plan['size'], 108 * 1024**3)
        self.assertEqual(plan['mirror_name'], 'USBStripe-' + plan['deployment_id'])
        self.assertEqual(review.phrase, 'DEPLOY STORAGE STRIPE ' + plan['deployment_id'][:8].upper())
        self.assertIn('NO REDUNDANCY', review.describe())
        self.assertIn('Losing one member', review.describe())
        self.assertNotIn('mode', plan)
        self.assertEqual(self.state_bytes(), before)
        self.assertEqual(self.fixture.domain.runner.files, files)
        self.assertEqual(self.runner.mutations, [])
        self.assertFalse(self.service.store.path.exists())

    def test_new_simple_deployment_verifies_every_stage_and_persists_final_receipt(self):
        files = copy.deepcopy(self.fixture.domain.runner.files)
        confirmation = self.confirmation()
        result = self.service.deploy(confirmation)
        self.assertEqual(result['status'], 'COMPLETE')
        self.assertEqual(result['stage'], 'FINAL_VERIFIED')
        self.assertIsNone(result['pending_stage'])
        self.assertTrue(result['io_verified'])
        self.assertEqual(result['authorized']['geometry'], SIMPLE.geometry)
        self.assertEqual(result['authorized']['size'], 108 * 1024**3)
        mirror = result['observed']['mirror']
        self.assertEqual((mirror['resiliency'], mirror['copies'], mirror['columns'], mirror['provisioning']),
                         ('Simple', 1, 4, 'Fixed'))
        self.assertEqual(mirror['footprint'], result['authorized']['size'])
        self.assertEqual(result['observed']['volume']['filesystem'], 'NTFS')
        self.assertEqual(set(self.fixture.domain.runner.files), set(files))
        self.assertEqual(self.runner.mutations, ['ATTACH_SLOT_' + str(s) for s in range(1, 5)] + list(STAGES[2:-1]))
        summary = self.fixture.journal.summary()
        self.assertEqual(summary['status'], 'CLEAR')
        record = summary['operations'][result['operation_id']]
        self.assertEqual(record['status'], 'SUCCEEDED')
        self.assertEqual(record['postcondition'], result)
        self.assertEqual([s['command'] for s in record['steps']], self.runner.mutations)
        self.assertTrue(all(s['result']['status'] == 'VERIFIED' for s in record['steps']))
        self.assertEqual(self.service.inspect()['status'], 'COMPLETE')

    def test_existing_mirror_or_simple_deployment_cannot_be_switched_or_recreated(self):
        for existing in (MIRROR, SIMPLE):
            fixture = deployment.StorageDeploymentTests()
            fixture.setUp()
            try:
                runner = SimpleDeploymentRunner(fixture.domain.runner) if existing == SIMPLE else fixture.runner
                fixture.service.runner_factory = lambda: runner
                review = fixture.service.review(mode=existing.resiliency)
                fixture.service.deploy(DeploymentConfirmation(review, review.phrase))
                state = fixture.service.store.path.read_bytes()
                manifest = fixture.domain.service.manifest.path.read_bytes()
                files = copy.deepcopy(fixture.domain.runner.files)
                commands = list(runner.mutations)
                for requested in (MIRROR, SIMPLE):
                    with self.subTest(existing=existing.resiliency, requested=requested.resiliency):
                        with self.assertRaises(DeploymentError):
                            fixture.service.review(mode=requested.resiliency)
                        plan = review.payload
                        plan.update(geometry=requested.geometry,
                                    mirror_name=requested.name_prefix + plan['deployment_id'],
                                    size=requested.conservative_size(plan['members']))
                        changed = DeploymentReview(json.dumps(plan))
                        with self.assertRaises(DeploymentError):
                            fixture.service.deploy(DeploymentConfirmation(changed, changed.phrase))
                self.assertEqual(fixture.service.store.path.read_bytes(), state)
                self.assertEqual(fixture.domain.service.manifest.path.read_bytes(), manifest)
                self.assertEqual(fixture.domain.runner.files, files)
                self.assertEqual(runner.mutations, commands)
            finally:
                fixture.doCleanups()

    def test_tampered_profile_name_columns_copies_or_old_phrase_blocks_before_first_write(self):
        confirmation = self.confirmation()
        for change in ('profile', 'name', 'columns', 'copies', 'boolean_copies',
                       'empty_continuation', 'empty_revision', 'empty_finalization'):
            plan = confirmation.review.payload
            if change == 'profile':
                plan.update(geometry=MIRROR.geometry, mirror_name=MIRROR.name_prefix + plan['deployment_id'],
                            size=MIRROR.conservative_size(plan['members']))
            elif change == 'name':
                plan['mirror_name'] = 'USBMirror-' + plan['deployment_id']
            elif change == 'columns':
                plan['geometry']['columns'] = 2
            elif change == 'copies':
                plan['geometry']['copies'] = 2
            elif change == 'boolean_copies':
                plan['geometry']['copies'] = True
            else:
                plan[change.removeprefix('empty_')] = {}
            changed = DeploymentReview(json.dumps(plan))
            with self.subTest(change=change), self.assertRaises((DeploymentError, ValueError)):
                self.service.deploy(DeploymentConfirmation(changed, confirmation.phrase))
        self.assertEqual(self.runner.mutations, [])
        self.assertFalse(self.service.store.path.exists())

    def test_actual_simple_profile_mismatch_aborts_before_initialization_or_format(self):
        for field, value in (('resiliency', 'Mirror'), ('copies', 2), ('copies', True), ('columns', 2), ('provisioning', 'Thin')):
            fixture = deployment.StorageDeploymentTests()
            fixture.setUp()
            try:
                runner = SimpleDeploymentRunner(fixture.domain.runner)
                fixture.service.runner_factory = lambda: runner
                review = fixture.service.review(mode='Simple')
                def wrong(observed):
                    if observed['mirror']:
                        observed['mirror'][field] = value
                    return observed
                runner.change = wrong
                with self.subTest(field=field, value=value), self.assertRaises(DeploymentError):
                    fixture.service.deploy(DeploymentConfirmation(review, review.phrase))
                self.assertNotIn('DISK_INITIALIZED', runner.mutations)
                self.assertNotIn('FORMAT_COMPLETED', runner.mutations)
                self.assertEqual(fixture.service.store.load()['deployment']['status'], 'RECOVERY REQUIRED')
            finally:
                fixture.doCleanups()

    def test_unsupported_simple_capacity_stops_before_virtual_disk_intent_without_resizing(self):
        confirmation = self.confirmation()
        self.runner.change = lambda observed: dict(observed, mirror_capacity=dict(
            supported=False, requested=confirmation.review.payload['size'], maximum=104 * 1024**3,
            minimum=2 * 1024**3, divisor=4 * 1024**3,
        ))
        with self.assertRaisesRegex(DeploymentError, 'supported size bounds'):
            self.service.deploy(confirmation)
        recorded = self.service.store.load()['deployment']
        self.assertEqual(recorded['status'], 'RECOVERY REQUIRED')
        self.assertEqual(recorded['stage'], 'POOL_CREATED')
        self.assertIsNone(recorded['pending_stage'])
        self.assertEqual(recorded['authorized']['size'], 108 * 1024**3)
        self.assertEqual(recorded['authorized']['geometry'], SIMPLE.geometry)
        self.assertNotIn('MIRROR_CREATED', self.runner.mutations)
        with self.assertRaises(DeploymentError):
            self.service.review_revision()

    def test_simple_pool_only_continuation_requires_new_phrase_and_preserves_exact_size(self):
        previous = self.stop_after_verified_simple_pool()
        history = copy.deepcopy(self.fixture.journal.load()['operations'])
        state = self.service.store.path.read_bytes()
        receipts = self.fixture.journal.path.read_bytes()
        commands = list(self.runner.mutations)
        self.fixture.domain.runner.mutate_rows = lambda rows: [dict(r, can_pool=False) for r in rows]
        review = self.service.review_continuation()
        self.assertEqual(review.payload['geometry'], SIMPLE.geometry)
        self.assertEqual(review.payload['size'], 108 * 1024**3)
        self.assertEqual(review.phrase, 'CONTINUE STORAGE STRIPE ' + review.payload['deployment_id'][:8].upper())
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertEqual(self.fixture.journal.path.read_bytes(), receipts)
        self.assertEqual(self.runner.mutations, commands)
        with self.assertRaises(DeploymentError):
            self.service.continue_deployment(DeploymentConfirmation(review, review.phrase.replace('CONTINUE', 'DEPLOY')))
        result = self.service.continue_deployment(DeploymentConfirmation(review, review.phrase))
        self.assertEqual(result['status'], 'COMPLETE')
        self.assertEqual(result['previous_deployment'], previous)
        self.assertEqual(result['authorized']['geometry'], SIMPLE.geometry)
        self.assertEqual(result['authorized']['size'], previous['authorized']['size'])
        self.assertEqual(self.runner.mutations[len(commands):], list(STAGES[3:-1]))
        self.assertEqual(self.runner.mutations.count('POOL_CREATED'), 1)
        summary = self.fixture.journal.summary()
        self.assertEqual(summary['status'], 'CLEAR')
        self.assertEqual(summary['resolved_operations'][previous['operation_id']], result['operation_id'])
        for identifier, record in history.items():
            self.assertEqual(summary['operations'][identifier], record)

    def test_simple_failure_and_interruption_at_each_major_stage_remain_incomplete(self):
        for interrupted in (False, True):
            for stage in ('ATTACH_SLOT_1', 'ATTACH_SLOT_4', *STAGES[2:-1]):
                fixture = deployment.StorageDeploymentTests()
                fixture.setUp()
                try:
                    runner = SimpleDeploymentRunner(fixture.domain.runner)
                    fixture.service.runner_factory = lambda: runner
                    review = fixture.service.review(mode='Simple')
                    confirmation = DeploymentConfirmation(review, review.phrase)
                    files = set(fixture.domain.runner.files)
                    if interrupted and stage.startswith('ATTACH_'):
                        attach = runner.attach
                        def interrupt(member, *, permanent=False):
                            attach(member, permanent=permanent)
                            if 'ATTACH_SLOT_' + str(member['slot']) == stage:
                                raise KeyboardInterrupt('Interrupted after original member attachment')
                        runner.attach = interrupt
                    elif interrupted:
                        runner.interrupt = stage
                    else:
                        runner.fault = stage
                    with self.subTest(stage=stage, interrupted=interrupted), self.assertRaises(KeyboardInterrupt if interrupted else RuntimeError):
                        fixture.service.deploy(confirmation)
                    recorded = fixture.service.store.load()['deployment']
                    self.assertEqual(recorded['status'], 'RECOVERY REQUIRED')
                    self.assertEqual(recorded['pending_stage'], stage)
                    self.assertNotEqual(recorded['stage'], 'FINAL_VERIFIED')
                    self.assertIsNotNone(recorded['traceback'])
                    self.assertEqual(set(fixture.domain.runner.files), files)
                    commands = list(runner.mutations)
                    restarted = StorageDeploymentService(fixture.domain.service, runner_factory=lambda: runner)
                    observed = restarted.inspect()
                    self.assertEqual(observed['status'], 'RECOVERY REQUIRED')
                    self.assertFalse(observed['live']['automatic_replay_allowed'])
                    for mode in ('Mirror', 'Simple'):
                        with self.assertRaises(DeploymentError):
                            restarted.review(mode=mode)
                    with self.assertRaises(DeploymentError):
                        restarted.deploy(confirmation)
                    self.assertEqual(runner.mutations, commands)
                    self.assertEqual(fixture.journal.load()['operations'][recorded['operation_id']]['status'], 'NEEDS_REVIEW')
                    self.assertTrue(all(c.startswith('ATTACH_SLOT_') or c in STAGES[2:-1] for c in commands))
                finally:
                    fixture.doCleanups()

    def test_simple_final_verification_failure_never_publishes_complete(self):
        confirmation = self.confirmation()
        snapshot = self.runner.snapshot
        def final_failure(plan, state):
            observed = snapshot(plan, state)
            if state['stage'] == 'IO_VERIFIED':
                observed['volume']['filesystem'] = 'RAW'
            return observed
        with patch.object(self.runner, 'snapshot', side_effect=final_failure), self.assertRaises(DeploymentError):
            self.service.deploy(confirmation)
        recorded = self.service.store.load()['deployment']
        self.assertEqual(recorded['stage'], 'IO_VERIFIED')
        self.assertEqual(recorded['status'], 'RECOVERY REQUIRED')
        self.assertIsNone(recorded['pending_stage'])
        self.assertEqual(self.fixture.journal.summary()['status'], 'NEEDS_REVIEW')
