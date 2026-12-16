"""Exercise real Qt thread boundaries with disposable PC state and fake USB calls."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_batch_operations as batch

from usb_array_manager.services.application_logging import (
    logged_operation,
    start_logging,
)


class GuiEventCorrelationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = batch.BatchOperationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.session = start_logging(directory.name, install_hooks=False)
        self.addCleanup(self.session.close)
        self.window = self.fixture.window

    def rows(self, operation_type):
        rows = [json.loads(line) for line in Path(self.session.events_path).read_text().splitlines()]
        return [r for r in rows if r["operation_type"] == operation_type and r["event_type"] == "operation_completed"]

    def test_single_probe_receipt_worker_and_cleanup_share_one_id_per_slot(self):
        @logged_operation
        def simulated_probe(device, **kwargs):
            return batch.probe_result(device.slot)

        with patch("usb_array_manager.ui.main_window.probe_vhdx_backend", side_effect=simulated_probe):
            self.window._start_vhdx_batch(performance=False, runs=1)
            self.fixture.finish()
        rows = self.rows("vhdx.probe")
        ids = set()
        for slot in range(1, 5):
            group = [r for r in rows if r["slot"] == slot]
            operation_ids = {r["operation_id"] for r in group}
            self.assertEqual(len(operation_ids), 1, (slot, group))
            ids.update(operation_ids)
            services = [r["details"]["service"].split(".")[-1] for r in group]
            for name in ("begin", "simulated_probe", "complete"):
                self.assertEqual(services.count(name), 1)
        self.assertEqual(len(ids), 4)

    def test_four_member_receipts_and_worker_share_one_id(self):
        result = self.fixture.together_result()

        @logged_operation
        def simulated_validation(devices, *, receipt, **kwargs):
            for member in result.members:
                receipt(member)
            return result

        with patch("usb_array_manager.ui.vhdx_together_worker.validate_vhdxs_together", side_effect=simulated_validation):
            self.window._start_vhdx_together()
            self.fixture.finish()
        rows = self.rows("vhdx.together")
        self.assertEqual(len({r["operation_id"] for r in rows}), 1)
        services = [r["details"]["service"].split(".")[-1] for r in rows]
        for name in ("begin_together", "simulated_validation", "complete_together"):
            self.assertEqual(services.count(name), 1)
        self.assertEqual(services.count("update_together"), 4)
