"""Exporter discovery and HTTP server code for lab nodes."""

import re

# ``ovs-vsctl --version`` prints e.g. "ovs-vsctl (Open vSwitch) 3.1.0".
_OVS_VERSION = re.compile(r"ovs-vsctl \(Open vSwitch\) (\d[\w.]*)")
OVS_VERSION_PREFIX = "ovs-"


def ovs_version(output: str) -> str | None:
    """Return the exporter identifier from ovs-vsctl output."""
    match = _OVS_VERSION.search(output)
    return f"{OVS_VERSION_PREFIX}{match.group(1)}" if match else None


def is_ovs(version: str) -> bool:
    return version.startswith(OVS_VERSION_PREFIX)


DEVICE_SERVER = r"""
class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.rstrip("/") not in ("", "/metrics"):
            self.send_error(404)
            return
        body = metrics().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


class Server(HTTPServer):
    def server_bind(self) -> None:
        self.socket.setsockopt(
            socket.SOL_SOCKET, socket.SO_BINDTODEVICE, DEVICE.encode() + b"\0"
        )
        super().server_bind()


if __name__ == "__main__":
    Server((BIND, PORT), Handler).serve_forever()
"""

COLLECTOR_SERVER = r"""
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/metrics", "/"):
            self.send_error(404)
            return
        body = metrics()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


if __name__ == "__main__":
    HTTPServer((BIND, PORT), Handler).serve_forever()
"""

TEXTFILE = r"""

def main():
    lines = metrics()
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(OUT), prefix=PREFIX)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        os.replace(tmp, OUT)
    except Exception:
        os.unlink(tmp)
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
"""
