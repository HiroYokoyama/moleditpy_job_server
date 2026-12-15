"""A daemon left running keeps renewing its LAN certificate."""

import asyncio

import pytest


class Context:
    def __init__(self, stop_after):
        self.loaded = []
        self.stop_after = stop_after

    def load_cert_chain(self, certfile, keyfile, password):
        self.loaded.append((certfile, keyfile, password))
        if len(self.loaded) == self.stop_after:
            raise LookupError("enough")


def test_the_running_daemon_reloads_a_renewed_certificate(tmp_path, monkeypatch):
    from job_server import server_app, tls
    from job_server.settings import Settings

    settings = Settings(
        data_dir=str(tmp_path), lan_tls=True, lan_bind_address="192.168.1.20"
    ).validate()
    first = tls.ensure_certificates(settings)
    calls = []
    real = tls.ensure_certificates

    def ensure(given):
        calls.append(given)
        if len(calls) == 1:
            raise OSError("synthetic lock held")
        return real(given)

    monkeypatch.setattr(tls, "ensure_certificates", ensure)
    monkeypatch.setattr(server_app, "RENEW_SECONDS", 0)
    context = Context(stop_after=1)
    with pytest.raises(LookupError):
        asyncio.run(asyncio.wait_for(server_app.renew_certificate(settings, context), 10))
    assert len(calls) == 2, "a failed check is tried again"
    assert context.loaded == [(first["certfile"], first["keyfile"], first["password"])]


def test_background_work_ends_with_the_listeners(monkeypatch):
    from job_server import server_app

    class Server:
        should_exit = False

        async def serve(self, sockets):
            return None

    class App:
        class router:
            @staticmethod
            def lifespan_context(app):
                from contextlib import asynccontextmanager

                @asynccontextmanager
                async def context():
                    yield

                return context()

    ended = []

    async def forever():
        try:
            await asyncio.sleep(3600)
        finally:
            ended.append(True)

    asyncio.run(asyncio.wait_for(server_app.run_listeners(App, [Server()], [[]], [forever()]), 10))
    assert ended == [True]
