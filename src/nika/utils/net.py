import socket


def pick_free_port(host: str = "0.0.0.0") -> int:
    """Bind to port 0 and return the OS-assigned free port."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])
