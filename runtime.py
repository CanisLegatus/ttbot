"""Portable process startup; all giveaway behavior stays in the worker."""
import errno
import os
import threading
from contextlib import contextmanager


@contextmanager
def worker_lock(path):
    # Keep the existing lock path and POSIX flock protocol. Never unlink the
    # file: another process may already have it open.
    with path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if isinstance(error, BlockingIOError) or (
                os.name == "nt" and error.errno in {errno.EACCES, errno.EAGAIN}
            ):
                raise SystemExit("Для этой базы уже работает обработчик розыгрышей") from None
            raise
        # The OS releases the lock on close and if the process dies.
        yield


@contextmanager
def webhook_server(*, background=False):
    from waitress import create_server, wasyncore

    from webhook import MAX_BODY, create_app

    try:
        port = int(os.getenv("WEBHOOK_PORT", "8080"))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise SystemExit("WEBHOOK_PORT должен быть целым числом от 1 до 65535") from None

    # Private socket map keeps shutdown scoped to this server.
    sockets = {}
    server = create_server(
        create_app(), host="127.0.0.1", port=port, map=sockets,
        threads=2, max_request_body_size=MAX_BODY, asyncore_loop_timeout=0.25,
    )
    thread = None
    try:
        if background:
            thread = threading.Thread(target=server.run, name="dev-webhook", daemon=True)
            thread.start()
        yield server, thread
    finally:
        server.task_dispatcher.shutdown()
        wasyncore.close_all(sockets, ignore_all=True)
        if thread is not None:
            thread.join(timeout=3)
