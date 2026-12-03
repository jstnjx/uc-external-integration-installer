"""Long-lived dashboard streams must not hold up a service restart."""
import os
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

os.environ["UC_INSTALLER_DISABLE_BACKGROUND"] = "1"
if "UC_INSTALLER_DATA" not in os.environ:
    _test_data = tempfile.TemporaryDirectory()
    os.environ["UC_INSTALLER_DATA"] = _test_data.name

import uc_installer as installer


class ShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_stream_ends_on_shutdown(self):
        stopping = threading.Event()
        request = Mock(headers={}, query_params={})
        request.is_disconnected = AsyncMock(return_value=False)
        with patch.multiple(installer, _shutdown_requested=stopping,
                            require_token=Mock(), api_dashboard=Mock(return_value={}),
                            api_jobs=Mock(return_value=[])):
            response = await installer.api_dashboard_stream(request)
            stream = response.body_iterator
            self.assertIn("event: dashboard", await anext(stream))
            stopping.set()
            # At most the current snapshot and heartbeat can still be emitted.
            remaining = [item async for item in stream]
            self.assertLessEqual(len(remaining), 2)
            installer.api_dashboard.assert_called_once()

    async def test_new_stream_does_not_poll_during_shutdown(self):
        stopping = threading.Event()
        stopping.set()
        request = Mock()
        with patch.multiple(installer, _shutdown_requested=stopping,
                            api_dashboard=Mock(), api_jobs=Mock()):
            response = await installer.api_dashboard_stream(request)
            self.assertEqual([item async for item in response.body_iterator], [])
            installer.api_dashboard.assert_not_called()
            installer.api_jobs.assert_not_called()
