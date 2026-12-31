"""Tests the API-key gate against a fake Ollama, on this PC (no GPU, no Colab needed).

    python -m unittest colab/tests/test_auth_proxy.py -v
"""
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

GATE = Path(__file__).resolve().parents[1] / "auth_proxy.py"
KEY = "test-key-0123456789abcdef"
STREAM_PARTS = [b'data: {"n": 1}\n\n', b'data: {"n": 2}\n\n', b"data: [DONE]\n\n"]
STREAM_GAP = 0.4  # seconds the fake model waits between parts


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeOllama(BaseHTTPRequestHandler):
    """Answers like Ollama's OpenAI API and records what it received."""
    protocol_version = "HTTP/1.1"
    seen = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        FakeOllama.seen.append(dict(self.headers))
        body = json.dumps({"data": [{"id": "qwen2.5:14b"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        FakeOllama.seen.append(dict(self.headers))
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert request["model"] == "qwen2.5:14b"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for part in STREAM_PARTS:
            self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            self.wfile.flush()
            time.sleep(STREAM_GAP)
        self.wfile.write(b"0\r\n\r\n")


class GateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.upstream_port, cls.gate_port = free_port(), free_port()
        cls.upstream = ThreadingHTTPServer(("127.0.0.1", cls.upstream_port), FakeOllama)
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()
        cls.gate = cls.start_gate(cls.gate_port, cls.upstream_port)

    @staticmethod
    def start_gate(gate_port, upstream_port):
        env = {**os.environ, "RFP_API_KEY": KEY, "PROXY_PORT": str(gate_port),
               "OLLAMA_UPSTREAM": f"127.0.0.1:{upstream_port}"}
        proc = subprocess.Popen([sys.executable, "-I", str(GATE)], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", gate_port), timeout=0.2).close()
                return proc
            except OSError:
                time.sleep(0.1)
        proc.kill()
        raise RuntimeError("gate did not start")

    @classmethod
    def tearDownClass(cls):
        cls.gate.kill()
        cls.gate.wait()
        cls.upstream.shutdown()
        cls.upstream.server_close()

    def request(self, method, path, key=None, body=None, port=None):
        conn = http.client.HTTPConnection("127.0.0.1", port or self.gate_port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        conn.request(method, path, body=json.dumps(body) if body else None, headers=headers)
        self.addCleanup(conn.close)
        return conn, conn.getresponse()

    def test_health_needs_no_key(self):
        _, resp = self.request("GET", "/health")
        self.assertEqual(resp.status, 200)
        self.assertEqual(json.loads(resp.read()), {"status": "ok"})

    def test_missing_key_is_refused(self):
        _, resp = self.request("GET", "/v1/models")
        self.assertEqual(resp.status, 401)

    def test_wrong_key_is_refused(self):
        _, resp = self.request("GET", "/v1/models", key="wrong-key-0123456789")
        self.assertEqual(resp.status, 401)

    def test_refused_post_never_reaches_the_model(self):
        FakeOllama.seen.clear()
        _, resp = self.request("POST", "/v1/chat/completions", key="wrong", body={"model": "qwen2.5:14b"})
        self.assertEqual(resp.status, 401)
        self.assertEqual(FakeOllama.seen, [])

    def test_right_key_passes_and_key_is_not_forwarded(self):
        FakeOllama.seen.clear()
        _, resp = self.request("GET", "/v1/models", key=KEY)
        self.assertEqual(resp.status, 200)
        self.assertIn("qwen2.5:14b", resp.read().decode())
        forwarded = {k.lower(): v for k, v in FakeOllama.seen[-1].items()}
        self.assertNotIn("authorization", forwarded)
        self.assertEqual(forwarded["host"], f"localhost:{self.upstream_port}")

    def test_answer_is_streamed_not_buffered(self):
        start = time.monotonic()
        _, resp = self.request("POST", "/v1/chat/completions", key=KEY,
                               body={"model": "qwen2.5:14b", "stream": True})
        self.assertEqual(resp.status, 200)
        first = resp.read1(65536)
        first_at = time.monotonic() - start
        rest = resp.read()
        total = time.monotonic() - start
        self.assertTrue(first.startswith(b"data:"))
        self.assertEqual(first + rest, b"".join(STREAM_PARTS))
        # the first part must arrive long before the model has finished
        self.assertLess(first_at, STREAM_GAP)
        self.assertGreaterEqual(total, STREAM_GAP * (len(STREAM_PARTS) - 1))

    def test_model_server_down_gives_502(self):
        port = free_port()
        gate = self.start_gate(port, free_port())  # nothing listens on that upstream port
        try:
            _, resp = self.request("GET", "/v1/models", key=KEY, port=port)
            self.assertEqual(resp.status, 502)
        finally:
            gate.kill()
            gate.wait()

    def test_short_key_is_rejected_at_start(self):
        env = {**os.environ, "RFP_API_KEY": "short"}
        proc = subprocess.run([sys.executable, "-I", str(GATE)], env=env, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("shorter than 16", proc.stderr)


if __name__ == "__main__":
    unittest.main()
