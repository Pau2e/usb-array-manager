import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import test_storage_deployment_windows as deployment_windows
from test_deployment_attachment_staging import staging_fixture
from usb_array_manager.services.storage_deployment_windows import WindowsDeploymentRunner
from usb_array_manager.services.production_vhdx import ProductionError


class RecoveryWindowsTests(unittest.TestCase):
    def runner(self):
        fixture,runner,member=deployment_windows.DeploymentWindowsTests().owned_runner()
        member.update(slot=1,virtual_identity=dict(physical_unique_id='owned-storage-id'))
        runner.owned_attachments=set()
        runner._open_image.side_effect=None; runner._open_image.return_value=fixture.handle
        def physical_path(handle,size,buffer):
            buffer.value=r'\\.\PhysicalDrive88'
            return 0
        runner.virtual=SimpleNamespace(GetVirtualDiskPhysicalPath=Mock(side_effect=physical_path))
        row=dict(id='owned-storage-id',object_id='fresh-object',device_id='88',bus='File Backed Virtual',
                 health='Healthy',size=member['logical_bytes'],can_pool=False)
        runner._query=Mock(return_value=[row])
        old=dict(physical_unique_id='owned-storage-id',physical_object_id='stale-object',image_id=fixture.stable)
        return runner,member,row,old

    def test_existing_readonly_native_proof_refreshes_numbers_without_detach_ownership(self):
        runner,member,row,old=self.runner()
        result=runner.rediscover_attachment(member,old)
        self.assertEqual(result['disk_number'],88)
        self.assertEqual(result['physical_unique_id'],'owned-storage-id')
        self.assertEqual(result['physical_object_id'],'fresh-object')
        self.assertFalse(runner.owned_attachments)
        runner._open_image.assert_called_with(member['path'],info_only=True)
        with self.assertRaises(ProductionError):runner.detach(member['path'])

    def test_mismatched_uniqueid_size_health_or_native_path_never_adopted(self):
        for field,value in (('id','foreign'),('size',1),('health','Warning'),('device_id','89'),('object_id','')):
            with self.subTest(field=field):
                runner,member,row,old=self.runner()
                row[field]=value
                with self.assertRaises(ProductionError):runner.rediscover_attachment(member,old)
                self.assertFalse(runner.owned_attachments)

    def test_existing_mirror_during_partial_rediscovery_preserves_strict_member_rules(self):
        plan,state,proof,observation=staging_fixture(1)
        backend=plan['backend_plan']; backend['size']=48*1024**3
        backend['geometry']=dict(resiliency='Mirror',copies=2,columns=2,provisioning='Fixed')
        state['identities']['mirror_id']='existing-mirror'
        observation['virtual_ids']=['existing-mirror']
        mirror=dict(id='existing-mirror',resiliency='Mirror',copies=2,columns=2,provisioning='Fixed',size=backend['size'])
        runner=object.__new__(WindowsDeploymentRunner)
        runner.staging_pool=Mock(return_value=observation)
        runner.recovery_mirrors=Mock(return_value=[mirror])
        runner.validate_recovery_pool(backend,state,proof)
        mirror['columns']=1
        with self.assertRaises(ProductionError):runner.validate_recovery_pool(backend,state,proof)
        mirror['columns']=2
        observation['members'][1]['id']='foreign-member'
        with self.assertRaises(ProductionError):runner.validate_recovery_pool(backend,state,proof)

    def test_zero_live_members_requires_all_four_exact_tombstones_never_promotes_them(self):
        plan,state,proof,observation=staging_fixture(0)
        backend=plan['backend_plan']; backend['size']=48*1024**3
        backend['geometry']=dict(resiliency='Mirror',copies=2,columns=2,provisioning='Fixed')
        state['identities']['mirror_id']='existing-mirror'
        observation['virtual_ids']=['existing-mirror']
        mirror=dict(id='existing-mirror',resiliency='Mirror',copies=2,columns=2,provisioning='Fixed',size=backend['size'])
        runner=object.__new__(WindowsDeploymentRunner)
        runner.staging_pool=Mock(return_value=observation)
        runner.recovery_mirrors=Mock(return_value=[mirror])
        runner.validate_recovery_pool(backend,state,proof)
        self.assertEqual(proof,{})
        observation['members'].pop()
        with self.assertRaises(ProductionError):runner.validate_recovery_pool(backend,state,proof)
