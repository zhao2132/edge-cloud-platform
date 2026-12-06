"""Start the persistent cloud with its local deployment secret."""

import asyncio
from contextlib import asynccontextmanager
import os

from .common import DeploymentError, Paths, ensure_admin_token


BUFFER_BYTES = 64 * 1024


def environment(paths, supplied):
    raw_port = supplied.get("CLOUD_PUBLIC_PORT", "18080")
    try:
        port = int(raw_port)
    except ValueError:
        raise DeploymentError("CLOUD_PUBLIC_PORT must be a port number.") from None
    if not 1 <= port <= 65535:
        raise DeploymentError("CLOUD_PUBLIC_PORT must be between 1 and 65535.")
    token = ensure_admin_token(paths)
    return dict(supplied, CLOUD_ADMIN_TOKEN=token, CLOUD_DB_PATH=str(paths.database),
                CLOUD_STREAM_ALLOWED_ORIGINS=f"http://127.0.0.1:{port},http://localhost:{port}")


async def _copy_stream(source, target):
    """Relay bytes with backpressure and preserve a TCP half-close."""
    while data := await source.read(BUFFER_BYTES):
        target.write(data)
        await target.drain()
    if target.can_write_eof():
        target.write_eof()
        await target.drain()
    else:
        target.close()


async def _forward(client_reader, client_writer, upstream_host, upstream_port):
    writers = [client_writer]
    pumps = []
    succeeded = False
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(
            upstream_host, upstream_port, limit=BUFFER_BYTES)
        writers.append(upstream_writer)
        pumps = [
            asyncio.create_task(_copy_stream(client_reader, upstream_writer)),
            asyncio.create_task(_copy_stream(upstream_reader, client_writer)),
        ]
        await asyncio.gather(*pumps)
        succeeded = True
    except OSError:
        # An absent server or ordinary client disconnect just closes the relay.
        pass
    finally:
        for pump in pumps:
            pump.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)
        for writer in writers:
            if succeeded:
                writer.close()
            else:
                # A cancelled or broken connection must not hang shutdown
                # waiting for a stalled peer to receive queued bytes.
                writer.transport.abort()
        await asyncio.gather(*(writer.wait_closed() for writer in writers),
                             return_exceptions=True)


@asynccontextmanager
async def relay(host, port, upstream_host, upstream_port):
    """Forward complete HTTP/TCP and WebSocket connections without rewriting them."""
    active = {}
    closing = False

    def accept(reader, writer):
        if closing:
            writer.close()
            return
        task = asyncio.create_task(_forward(reader, writer, upstream_host, upstream_port))
        active[task] = writer
        task.add_done_callback(lambda done: active.pop(done, None))

    server = await asyncio.start_server(accept, host, port, limit=BUFFER_BYTES)
    try:
        yield server
    finally:
        closing = True
        server.close()
        pending = tuple(active.items())
        for task, writer in pending:
            # Also close clients whose relay coroutine has yet to start.
            writer.transport.abort()
            task.cancel()
        await asyncio.gather(*(task for task, _ in pending), return_exceptions=True)
        await server.wait_closed()


async def serve():
    import uvicorn

    # Docker publishes the relay on the host loopback. The actual application
    # continues to accept cleartext local management only from a loopback peer.
    # Ignore client-supplied proxy headers rather than trusting forged IPs.
    config = uvicorn.Config("app.main:app", host="127.0.0.1", port=18080,
                            proxy_headers=False)
    server = uvicorn.Server(config)
    async with relay("0.0.0.0", 18081, "127.0.0.1", 18080):
        await server.serve()


def main():
    try:
        os.environ.update(environment(Paths(), os.environ))
        asyncio.run(serve())
    except DeploymentError as error:
        raise SystemExit(str(error)) from None
    except OSError:
        raise SystemExit("Unable to read persistent cloud state or launch the server.") from None


if __name__ == "__main__":
    main()
