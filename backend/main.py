"""Local Agent Hub server. Bind and claim the data directory before recovery."""

import asyncio
import logging
import os
import socket
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler

import uvicorn

from hub.api import DATA, create_app

HOST = "127.0.0.1"
PORT = 8765


@contextmanager
def exclusive(root):
    # Keep ownership until lifespan shutdown has closed SQLite, even after
    # uvicorn stops accepting connections. OS locks also release on crashes.
    root.mkdir(parents=True, exist_ok=True)
    with (root / "service.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def serve(root=DATA, port=PORT):
    with socket.socket() as listener:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind((HOST, port))
        with exclusive(root):

            def shutdown():
                server.should_exit = True

            app = create_app(root, shutdown=shutdown)
            config = uvicorn.Config(
                app,
                host=HOST,
                port=port,
                access_log=False,
                timeout_graceful_shutdown=10,
            )
            server = uvicorn.Server(config)
            log = logging.getLogger("uvicorn")
            handler = RotatingFileHandler(
                root / "service.log", maxBytes=2**20, backupCount=3, encoding="utf8"
            )
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(message)s")
            )
            log.addHandler(handler)
            marker = root / "service.instance"
            try:
                marker.write_text(app.state.instance, encoding="ascii")
                asyncio.run(server.serve(sockets=[listener]))
            finally:
                log.removeHandler(handler)
                handler.close()
                marker.unlink(missing_ok=True)


if __name__ == "__main__":
    serve()
