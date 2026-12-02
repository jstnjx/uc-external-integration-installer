"""Port replacement regressions independent of Docker and application startup."""
import ast
import socket
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SOURCE = Path(__file__).resolve().parents[1] / "uc_installer.py"
tree = ast.parse(SOURCE.read_text())
ns = {"socket": socket, "time": time, "shutil": __import__("shutil"),
      "subprocess": __import__("subprocess")}
names = {"_host_port_bound", "_wait_for_port_release"}
exec(compile(ast.Module(body=[node for node in tree.body
    if isinstance(node, ast.FunctionDef) and node.name in names],
    type_ignores=[]), str(SOURCE), "exec"), ns)


class PortTests(unittest.TestCase):
    def test_listener_and_time_wait(self):
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            self.assertTrue(ns["_host_port_bound"](port))
            with socket.create_connection(("127.0.0.1", port)) as client:
                connection, _ = listener.accept()
                with connection:
                    connection.shutdown(socket.SHUT_WR)
                    self.assertEqual(client.recv(1), b"")
                    client.shutdown(socket.SHUT_WR)
                    self.assertEqual(connection.recv(1), b"")
        self.assertFalse(ns["_host_port_bound"](port))

    def test_wait_for_delayed_release(self):
        job = Mock()
        with patch.dict(ns, {"_host_port_bound": Mock(side_effect=[True, True, False])}):
            ns["_wait_for_port_release"](8019, job, timeout=2)
        job.log.assert_any_call("TCP port 8019 released")

    def test_unrelated_listener_is_not_terminated(self):
        job = Mock()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            with self.assertRaisesRegex(RuntimeError, "remains unavailable"):
                ns["_wait_for_port_release"](port, job, timeout=0)
            self.assertTrue(ns["_host_port_bound"](port))


if __name__ == "__main__":
    unittest.main()
