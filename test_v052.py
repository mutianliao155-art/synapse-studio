"""v0.5.2 regression test for SSE idle client disconnect cleanup (P2-2 residual)."""
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from studio import Handler, Server, Studio


class TestV052IdleSseDisconnect(unittest.TestCase):
    def test_idle_client_disconnect_frees_slot_and_thread_quickly(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Studio(Path(tmp))
            server = Server(("127.0.0.1", 0), Handler)
            server.app = app
            server.token = "tok-v052-idle-test"
            server.address = f"127.0.0.1:{server.server_port}"
            srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            srv_thread.start()
            try:
                # 1. Open SSE stream and verify connected event is received
                s1 = socket.create_connection(("127.0.0.1", server.server_port), timeout=3.0)
                req = (
                    f"GET /api/events?session={server.token} HTTP/1.1\r\n"
                    f"Host: {server.address}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii")
                s1.sendall(req)
                buf = b""
                while b"event: connected\n" not in buf:
                    chunk = s1.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                def sub_count():
                    with app.events._lock:
                        return len(app.events._subs)

                self.assertIn(b"event: connected\n", buf)
                self.assertEqual(sub_count(), 1)

                # Confirm a healthy idle stream stays open across >1 poll slice
                time.sleep(0.75)
                self.assertEqual(sub_count(), 1)

                # Snapshot live handler threads before closing client socket
                before_threads = {t.ident for t in threading.enumerate()}
                t0 = time.monotonic()
                s1.close()

                # Wait up to 2.0s for subscriber slot to return to 0 without any broadcast
                deadline = t0 + 2.0
                while time.monotonic() < deadline and sub_count() > 0:
                    time.sleep(0.05)
                elapsed = time.monotonic() - t0
                self.assertEqual(
                    sub_count(),
                    0,
                    f"SSE subscriber slot still occupied after {elapsed:.2f}s idle client close",
                )
                self.assertLess(elapsed, 2.0)

                # Also verify the handler thread exits promptly (thread count drops)
                thread_deadline = time.monotonic() + 1.0
                while time.monotonic() < thread_deadline:
                    cur_threads = {t.ident for t in threading.enumerate()}
                    if len(before_threads - cur_threads) >= 1:
                        break
                    time.sleep(0.05)
                cur_threads = {t.ident for t in threading.enumerate()}
                self.assertGreaterEqual(
                    len(before_threads - cur_threads),
                    1,
                    "SSE HTTP handler thread did not exit after idle client disconnect",
                )
            finally:
                app.quit = True
                app.events.close()
                server.shutdown()
                server.server_close()
                app.close()
                srv_thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
