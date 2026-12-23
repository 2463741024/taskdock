import socket
import ssl
import time


def connect_validated(connection, addresses, hostname, *, tls):
    """Connect to one of the caller's validated addresses under a shared budget."""
    deadline = time.monotonic() + 5
    for index, (family, kind, proto, _, address) in enumerate(addresses):
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            raise TimeoutError()
        attempt_deadline = now + remaining / (len(addresses) - index)
        try:
            connection.sock = socket.socket(family, kind, proto)
            connection.sock.settimeout(max(0.001, attempt_deadline - time.monotonic()))
            connection.sock.connect(address)
            if tls:
                connection.sock.settimeout(max(0.001, attempt_deadline - time.monotonic()))
                connection.sock = ssl.create_default_context().wrap_socket(
                    connection.sock, server_hostname=hostname)
            connection.sock.settimeout(5)
            return
        except OSError:
            connection.close()
    raise OSError("No validated address connected")
