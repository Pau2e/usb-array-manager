import subprocess
import unittest
from unittest.mock import patch

from usb_array_manager.services import windows_cim
from usb_array_manager.services.attachment_reconciliation import terminal_recovery_parent
from usb_array_manager.services.production_vhdx import ProductionError, digest
from usb_array_manager.services.recovery_continuation import FINAL_INVENTORY_TIMEOUT


class RecoveryReceiptGuardTests(unittest.TestCase):
    def test_missing_prior_recovery_receipt_is_a_production_error(self):
        deployment = {'id': 'array'}
        previous = {'status': 'RECOVERED', 'operation_id': 'absent',
                    'source': {'deployment_digest': digest(deployment)}}
        with self.assertRaisesRegex(ProductionError, 'successful receipt'):
            terminal_recovery_parent(previous, {}, deployment)

    def test_final_inventory_timeout_matches_the_detector_message(self):
        # Recorded stops are matched by exact text; the detector must keep producing it.
        timeout = subprocess.TimeoutExpired('powershell.exe', 20)
        with patch.object(windows_cim, 'run_logged', side_effect=timeout), \
                self.assertRaises(windows_cim.DeviceDetectionError) as caught:
            windows_cim.detect_usb_storage_devices()
        self.assertEqual(str(caught.exception), FINAL_INVENTORY_TIMEOUT)


if __name__ == '__main__':
    unittest.main()
