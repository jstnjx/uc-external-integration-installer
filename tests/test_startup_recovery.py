"""Regression coverage for orphan reconciliation during startup."""
import os
import tempfile
import unittest
from unittest.mock import Mock, PropertyMock, patch

from docker.errors import ImageNotFound

os.environ["UC_INSTALLER_DISABLE_BACKGROUND"] = "1"
if "UC_INSTALLER_DATA" not in os.environ:
    _test_data = tempfile.TemporaryDirectory()
    os.environ["UC_INSTALLER_DATA"] = _test_data.name

import uc_installer as installer


class StartupRecoveryTests(unittest.TestCase):
    def test_missing_image_does_not_block_other_adoptions_or_queue_recovery(self):
        missing = Mock()
        missing.name = "missing-image"
        missing.attrs = {"Image": "sha256:missing", "Config": {"Image": "local:old", "Labels": {}}}
        healthy = Mock()
        healthy.name = "healthy"
        healthy.attrs = {"Image": "sha256:healthy", "Config": {"Image": "local:good", "Labels": {}}}
        healthy.image = Mock(id="sha256:healthy", tags=["local:good"])
        state = {"integrations": {}}
        docker = Mock()
        docker.containers.list.return_value = [missing, healthy]
        with patch.object(type(missing), "image", new_callable=PropertyMock, create=True) as image, \
                patch.multiple(installer, get_docker=Mock(return_value=docker),
                               load_state=Mock(return_value=state), save_state=Mock(),
                               find_integration=Mock(return_value=None),
                               _deployment_pending=Mock(return_value=[]),
                               record_event=Mock(), recover_import=Mock(),
                               resume_frozen=Mock(), _cleanup_backup_work=Mock(),
                               journals=Mock(return_value=[]), _recover_queued_jobs=Mock(),
                               _recover_update_batches=Mock(), _startup_ready=Mock(),
                               _settings_cache=None, _alerts_cache=None):
            image.side_effect = ImageNotFound("missing image")
            installer._startup_reconcile()
            self.assertEqual(state["integrations"]["missing-image"]["image"], "local:old")
            self.assertEqual(state["integrations"]["missing-image"]["image_id"], "sha256:missing")
            self.assertEqual(state["integrations"]["healthy"]["image"], "local:good")
            installer.save_state.assert_called_once_with(state)
            installer._recover_queued_jobs.assert_called_once()
            installer._recover_update_batches.assert_called_once()
            installer._startup_ready.set.assert_called_once()
            errors = [c.args for c in installer.record_event.call_args_list if c.args[0] == "error"]
            self.assertEqual(len(errors), 1)
            self.assertEqual(errors[0][1], "missing-image")
            installer.record_event.reset_mock()
            installer.reconcile_state()
            installer.record_event.assert_not_called()

    def test_untagged_image_uses_immutable_id(self):
        container = Mock()
        container.name = "untagged"
        container.attrs = {"Image": "sha256:original", "Config": {"Image": "local:old", "Labels": {}}}
        container.image = Mock(id="sha256:original", tags=[])
        docker = Mock()
        docker.containers.list.return_value = [container]
        state = {"integrations": {}}
        with patch.multiple(installer, get_docker=Mock(return_value=docker),
                            load_state=Mock(return_value=state), save_state=Mock(),
                            find_integration=Mock(return_value=None),
                            _deployment_pending=Mock(return_value=[]), record_event=Mock()):
            installer.reconcile_state()
            self.assertEqual(state["integrations"]["untagged"]["image"], "sha256:original")
            self.assertEqual(state["integrations"]["untagged"]["image_id"], "sha256:original")
