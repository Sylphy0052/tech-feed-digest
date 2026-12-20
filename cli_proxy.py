"""Bridge the CLI's private loopback to one checked HTTPS destination."""
import asyncio
import os
import socket
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

HOST = "api.anthropic.com"
SOCKET = "/cli/proxy.sock"


@contextmanager
def gateway():
    # Listen before launching the sandbox so even the first CONNECT can queue.
    with tempfile.TemporaryDirectory() as work, socket.socket(socket.AF_UNIX) as listener:
        path = str(Path(work) / "proxy.sock")
        # Keep the Unix socket address short even with a deeply nested TMPDIR.
        directory = os.open(work, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            listener.bind(f"/proc/self/fd/{directory}/proxy.sock")
        finally:
            os.close(directory)
        listener.listen(16)
        fd = listener.fileno()
        with subprocess.Popen([sys.executable, "-EsB", __file__, str(fd)], env={},
                              pass_fds=(fd,), stdin=subprocess.PIPE,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proxy:
            try:
                yield ["--ro-bind", path, SOCKET, "--ro-bind", __file__, "/cli/proxy.py"]
            finally:
                proxy.terminate()


async def connect_public(client, reply):
    from reader import address

    header = await asyncio.wait_for(client.readuntil(b"\r\n\r\n"), 5)
    line = header.split(b"\r\n", 1)[0]
    if line not in (f"CONNECT {HOST}:443 HTTP/1.1".encode(), f"CONNECT {HOST}:443 HTTP/1.0".encode()):
        reply.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
        await reply.drain()
        return
    # Connect to the validated numeric address. TLS stays end to end with Claude.
    ip = await asyncio.to_thread(address, HOST, 443)
    remote = await asyncio.wait_for(asyncio.open_connection(ip, 443, family=socket.AF_INET), 6)
    reply.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    return remote


async def copy(source, dest):
    while chunk := await source.read(65536):
        dest.write(chunk)
        await dest.drain()
    dest.write_eof()


async def relay(client, reply, *, inside):
    upstream = None
    try:
        remote = await asyncio.open_unix_connection(SOCKET) if inside else await connect_public(client, reply)
        if remote is None:
            return
        response, upstream = remote
        await asyncio.gather(copy(client, upstream), copy(response, reply))
    except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
        # Reject incomplete requests and failed connections without logging payloads.
        return
    finally:
        reply.close()
        if upstream:
            upstream.close()


async def main():
    if sys.argv[1] == "--inside":
        # No host network interfaces exist here. Direct connections cannot bypass
        # the gateway, even when a client ignores HTTPS_PROXY.
        server = await asyncio.start_server(lambda r, w: relay(r, w, inside=True), "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            os.environ["HTTPS_PROXY"] = f"http://127.0.0.1:{port}"
            cli = await asyncio.create_subprocess_exec("/cli/claude", *sys.argv[2:],
                                                       stderr=subprocess.DEVNULL)
            # A successful sandbox launch alone does not mean the CLI started.
            os.write(2, b"\0")
            return await cli.wait()

    listener = socket.socket(fileno=int(sys.argv[1]))
    server = await asyncio.start_unix_server(lambda r, w: relay(r, w, inside=False),
                                             sock=listener, limit=16384)
    async with server:
        # The app holds the other end of this pipe until it exits.
        loop = asyncio.get_running_loop()
        closed = asyncio.Event()
        loop.add_reader(0, closed.set)
        await closed.wait()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
