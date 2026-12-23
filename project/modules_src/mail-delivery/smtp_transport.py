"""One wall-clock budget for a synchronous smtplib session."""
import socket
import threading
import time
from concurrent.futures import Future


_resolver_slots = threading.BoundedSemaphore(4)


def _resolve(host, port, result):
    # getaddrinfo has no timeout. A late resolver owns no SMTP socket or message.
    try:
        result.set_result(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM))
    except Exception as exc:
        result.set_exception(exc)
    finally:
        _resolver_slots.release()


class Transport:
    def __init__(self, deadline, context, implicit_tls):
        self.deadline = deadline
        self.context = context
        self.implicit_tls = implicit_tls

    def remaining(self):
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    def connect(self, host, port, timeout):
        result = Future()
        if not _resolver_slots.acquire(timeout=self.remaining()):
            raise TimeoutError
        try:
            self.remaining()
            threading.Thread(target=_resolve, args=(host, port, result), daemon=True).start()
        except BaseException:
            _resolver_slots.release()
            raise
        addresses = result.result(timeout=self.remaining())
        for family, kind, proto, _, address in addresses:
            self.remaining()
            raw = None
            try:
                raw = socket.socket(family, kind, proto)
                raw.settimeout(self.remaining())
                raw.connect(address)
            except OSError:
                if raw is not None:
                    raw.close()
                continue
            sock = _Socket(raw, self.remaining)
            if self.implicit_tls:
                try:
                    return self.wrap_socket(sock, server_hostname=host)
                except BaseException:
                    sock.close()
                    raise
            return sock
        raise OSError

    def wrap_socket(self, sock, *, server_hostname):
        sock.raw.settimeout(self.remaining())
        secure = self.context.wrap_socket(sock.raw, server_hostname=server_hostname)
        return _Socket(secure, self.remaining)


class _Socket:
    """smtplib only needs sendall, makefile('rb') and close on this connection."""
    def __init__(self, raw, remaining):
        self.raw = raw
        self.remaining = remaining

    def close(self):
        self.raw.close()

    def sendall(self, data):
        view = memoryview(data)
        while view:
            self.raw.settimeout(self.remaining())
            count = self.raw.send(view)
            if not count:
                raise ConnectionError
            view = view[count:]

    def makefile(self, mode):
        return _ReplyReader(self)


class _ReplyReader:
    def __init__(self, sock):
        self.sock = sock
        self.buffer = bytearray()

    def close(self):
        self.buffer.clear()

    def readline(self, limit):
        # Buffered socket.readline can perform many independent waits for one line.
        while True:
            timeout = self.sock.remaining()
            end = self.buffer.find(b"\n", 0, limit) + 1
            if end or len(self.buffer) >= limit:
                size = end or limit
                line = bytes(self.buffer[:size])
                del self.buffer[:size]
                return line
            self.sock.raw.settimeout(timeout)
            chunk = self.sock.raw.recv(4096)
            if not chunk:
                raise ConnectionError
            self.buffer.extend(chunk)
