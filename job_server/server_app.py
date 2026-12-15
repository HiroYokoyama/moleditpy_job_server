import logging
import os
import asyncio
import copy
import signal
import ssl
import threading
from contextlib import contextmanager

import uvicorn

from . import PLUGIN_VERSION
from .api import create_app
from .lifecycle import TIME_FORMAT
from .listeners import listener_sockets, tls_listener_sockets


def log_config():
    """Uvicorn's console logging with the time on each line of startup.log."""
    config = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    for formatter in config["formatters"].values():
        formatter["fmt"] = "%(asctime)s " + formatter["fmt"]
        formatter["datefmt"] = TIME_FORMAT
    return config


class CoordinatedServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self):
        yield


@contextmanager
def stopping_on_signals(stop):
    """Call ``stop`` on SIGINT or SIGTERM, so ``serve`` still closes down in its own ``finally``.

    Uvicorn's own handling re-raises the signal after shutting down, which ends
    the process before the database is closed and the stop is logged.
    """
    previous = {}
    if threading.current_thread() is threading.main_thread():
        for number in (signal.SIGINT, signal.SIGTERM):
            previous[number] = signal.signal(number, stop)
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


#: How often a running daemon checks that its LAN certificate is not about to expire.
RENEW_SECONDS = 12 * 3600


async def renew_certificate(settings, context):
    """Renew the LAN certificate while the daemon runs, so it never serves an expired one.

    The certificate lasts a year and is replaced in its last 30 days; a daemon
    left running that long would otherwise keep the one it started with.
    """
    from .tls import ensure_certificates

    while True:
        await asyncio.sleep(RENEW_SECONDS)
        try:
            material = await asyncio.to_thread(ensure_certificates, settings)
            context.load_cert_chain(material["certfile"], material["keyfile"], material["password"])
        except (OSError, ValueError, RuntimeError) as exc:
            logging.warning(
                "Renewing the local HTTPS certificate in %s failed; trying again in %d s: %s",
                settings.root / "tls",
                RENEW_SECONDS,
                exc,
            )


async def run_listeners(app, servers, groups, background=()):
    async def run(server, streams):
        try:
            await server.serve(sockets=streams)
        except SystemExit as exc:
            raise RuntimeError("A server listener failed to start") from exc

    async with app.router.lifespan_context(app):
        tasks = [
            asyncio.create_task(run(server, streams)) for server, streams in zip(servers, groups)
        ]
        helpers = [asyncio.create_task(work) for work in background]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for helper in helpers:
                helper.cancel()
            for server in servers:
                server.should_exit = True
            results = await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*helpers, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result


def run_https(app, config, settings, http_streams):
    from .tls import ensure_certificates

    material = ensure_certificates(settings)
    config.lifespan = "off"
    secure = uvicorn.Config(
        app,
        host=settings.lan_bind_address,
        port=settings.tls_port,
        lifespan="off",
        proxy_headers=False,
        access_log=False,
        limit_concurrency=settings.max_connections,
        timeout_keep_alive=5,
        timeout_graceful_shutdown=10,
        log_config=log_config(),
        ssl_certfile=material["certfile"],
        ssl_keyfile=material["keyfile"],
        ssl_keyfile_password=material["password"],
        ssl_version=ssl.PROTOCOL_TLS_SERVER,
        ssl_ciphers="ECDHE+AESGCM:ECDHE+CHACHA20",
    )
    secure.load()
    secure.ssl.minimum_version = ssl.TLSVersion.TLSv1_2
    servers = [CoordinatedServer(config), CoordinatedServer(secure)]
    app.state.listeners_ready = lambda: all(server.started for server in servers)

    def stop(*args):
        for server in servers:
            server.should_exit = True

    app.state.shutdown = stop
    with stopping_on_signals(stop), tls_listener_sockets(settings) as secure_streams:
        asyncio.run(
            run_listeners(
                app,
                servers,
                [http_streams, secure_streams],
                [renew_certificate(settings, secure.ssl)],
            )
        )


def serve(settings):
    from .runtime import ensure_secure_dependencies

    settings.validate()
    ensure_secure_dependencies()
    if not settings.allow_privileged:
        if os.name == "nt":
            import ctypes

            privileged = bool(ctypes.windll.shell32.IsUserAnAdmin())
        else:
            privileged = os.geteuid() == 0
        if privileged:
            raise RuntimeError(
                "Run under a low-privilege service account (allow_privileged is for isolated CI only)"
            )
    settings.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    (settings.root / "logs").mkdir(exist_ok=True, mode=0o700)
    logging.basicConfig(
        filename=settings.root / "logs" / "daemon.log",
        encoding="utf-8",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt=TIME_FORMAT,
    )
    logging.info(
        "Job Server %s starting (pid %d, port %d, data %s)",
        PLUGIN_VERSION,
        os.getpid(),
        settings.port,
        settings.root,
    )
    app = create_app(settings)
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=settings.port,
        proxy_headers=False,
        access_log=False,
        limit_concurrency=settings.max_connections,
        timeout_keep_alive=5,
        timeout_graceful_shutdown=10,
        log_config=log_config(),
    )
    try:
        with listener_sockets(settings) as streams:
            if settings.lan_tls:
                run_https(app, config, settings, streams)
            else:
                server = CoordinatedServer(config)

                def stop(*args):
                    server.should_exit = True

                app.state.shutdown = stop
                with stopping_on_signals(stop):
                    server.run(sockets=streams)
    finally:
        app.state.db.close()
        logging.info("Job Server %s stopped (pid %d)", PLUGIN_VERSION, os.getpid())
