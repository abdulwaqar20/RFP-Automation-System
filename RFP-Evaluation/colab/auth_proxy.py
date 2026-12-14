"""API-key gate in front of Ollama, for the Colab model worker.

The public Cloudflare link points here, not at Ollama. Every request must carry
`Authorization: Bearer <key>` (what OpenAI-style clients send as their api_key);
anything else gets 401 and never reaches the model. Accepted requests are passed
to Ollama and the answer is streamed back as it arrives, so long generations keep
the tunnel alive (Cloudflare drops requests that stay silent for 100 seconds).

Settings come from the environment:
    RFP_API_KEY      required, at least 16 characters
    PROXY_PORT       default 8080
    OLLAMA_UPSTREAM  default 127.0.0.1:11434

Standard library only, so it runs on Colab without installing anything.
GET /health answers without a key (it says nothing about the model) so a client
can check that the worker is up.
"""
import hmac
import http.client
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API_KEY = os.environ.get("RFP_API_KEY", "")
PORT = int(os.environ.get("PROXY_PORT", "8080"))
_host, _, _port = os.environ.get("OLLAMA_UPSTREAM", "127.0.0.1:11434").partition(":")
UPSTREAM_HOST, UPSTREAM_PORT = _host, int(_port or 11434)
UPSTREAM_TIMEOUT = 900  # seconds without any byte from Ollama before giving up

# Headers that belong to one connection, or that this gate sets itself, are not passed on
SKIP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade", "host", "authorization", "content-length",
}


class Gate(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "rfp-gate"
    sys_version = ""

    def log_message(self, fmt, *args):  # never logs headers, so the key never reaches a log
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    def _authorized(self) -> bool:
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(token.strip().encode(), API_KEY.encode())

    def _reply(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _handle(self) -> None:
        if self.path == "/health":
            return self._reply(200, {"status": "ok"})
        if not self._authorized():
            self.close_connection = True  # don't read an unauthorized body, just hang up after replying
            return self._reply(401, {"error": "missing or wrong API key"})
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            self.close_connection = True
            return self._reply(411, {"error": "send the request body with a Content-Length"})

        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in SKIP_HEADERS}
        headers["Host"] = f"localhost:{UPSTREAM_PORT}"  # Ollama only answers requests addressed to localhost

        upstream = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=UPSTREAM_TIMEOUT)
        try:
            try:
                upstream.request(self.command, self.path, body=body, headers=headers)
                resp = upstream.getresponse()
            except OSError as exc:
                return self._reply(502, {"error": f"model server unreachable: {exc}"})

            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() not in SKIP_HEADERS:
                    self.send_header(k, v)
            if self.command == "HEAD":
                self.send_header("Content-Length", resp.getheader("Content-Length", "0"))
                self.end_headers()
                return
            # Re-chunk whatever Ollama sends, as soon as it sends it
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while True:
                chunk = resp.read1(65536)
                if not chunk:
                    break
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # the caller went away; stop forwarding
        except OSError:
            # Ollama stopped mid-answer: the reply is already started, so all we can do is cut it
            self.close_connection = True
        finally:
            upstream.close()

    do_GET = do_POST = do_DELETE = do_HEAD = _handle


def main() -> None:
    if len(API_KEY) < 16:
        sys.exit("RFP_API_KEY is missing or shorter than 16 characters")
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Gate)
    server.daemon_threads = True
    print(f"API-key gate on 127.0.0.1:{PORT} -> {UPSTREAM_HOST}:{UPSTREAM_PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
