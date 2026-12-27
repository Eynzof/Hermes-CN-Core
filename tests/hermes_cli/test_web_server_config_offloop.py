"""GET /api/config must not block the event loop on _SKILLS_PROFILE_LOCK.

Regression for a captured 1.044s gateway stall: the endpoint entered
``_profile_scope`` (which acquires the process-wide ``_SKILLS_PROFILE_LOCK``)
directly on the asyncio event loop, so any slow lock-holder in a worker
thread froze every request and WebSocket in the gateway. The handler now
runs the scope + ``load_config()`` in ``asyncio.to_thread``.
"""

import asyncio
import threading
import time

import pytest
import hermes_cli.config as _cfg_mod
import hermes_cli.web_server_profiles as _web_server_profiles


class TestGetConfigOffLoop:
    @pytest.fixture(autouse=True)
    def _home(self, _isolate_hermes_home):
        pass

    def test_get_config_returns_data(self):
        """The threaded path still returns the normalized, filtered config."""
        try:
            from starlette.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi/starlette not installed")
        from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN

        client = TestClient(app)
        client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
        resp = client.get("/api/config")
        assert resp.status_code == 200
        body = resp.json()
        assert isinstance(body, dict)
        assert not any(k.startswith("_") for k in body)

    def test_loop_stays_responsive_while_profile_lock_held(self, monkeypatch):
        """GET /api/config must neither block on _SKILLS_PROFILE_LOCK (P-198)
        nor stall the asyncio event loop while load_config() runs off-thread."""
        try:
            import httpx
        except ImportError:
            pytest.skip("httpx not installed")
        from hermes_cli import web_server

        release_lock = threading.Event()
        lock_acquired = threading.Event()
        read_entered = threading.Event()
        release_read = threading.Event()
        real_load_config = _cfg_mod.load_config

        def _gated_load_config(*args, **kwargs):
            read_entered.set()
            release_read.wait(5.0)
            return real_load_config(*args, **kwargs)

        monkeypatch.setattr(_cfg_mod, "load_config", _gated_load_config)

        def _holder():
            with _web_server_profiles._SKILLS_PROFILE_LOCK:
                lock_acquired.set()
                release_lock.wait(10.0)

        async def _scenario():
            holder = threading.Thread(target=_holder)
            holder.start()
            loop = asyncio.get_running_loop()
            assert await loop.run_in_executor(None, lock_acquired.wait, 5), (
                "holder thread never acquired _SKILLS_PROFILE_LOCK"
            )

            ticks = 0
            transport = httpx.ASGITransport(app=web_server.app)
            try:
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver"
                ) as client:
                    client.headers[web_server._SESSION_HEADER_NAME] = (
                        web_server._SESSION_TOKEN
                    )
                    req_task = asyncio.create_task(client.get("/api/config"))
                    # Must enter load_config() immediately WITHOUT waiting for _SKILLS_PROFILE_LOCK.
                    entered = await loop.run_in_executor(None, read_entered.wait, 2.0)
                    assert entered, "/api/config blocked behind _SKILLS_PROFILE_LOCK"
                    # Event loop stays responsive while worker thread waits on read_entered/release_read.
                    for _ in range(10):
                        await asyncio.sleep(0)
                        ticks += 1
                    release_read.set()
                    resp = await asyncio.wait_for(req_task, timeout=5.0)
                    assert not release_lock.is_set()
            finally:
                release_read.set()
                release_lock.set()
                holder.join()

            assert resp.status_code == 200
            return ticks

        ticks = asyncio.run(_scenario())
        assert ticks >= 10


class TestRouterOffLoop:
    """Mounted routers (skills/mcp/tools) hold the same locks — they must not
    do it on the event loop either (same bug class as /api/config)."""

    @pytest.fixture(autouse=True)
    def _home(self, _isolate_hermes_home):
        pass

    def test_get_skills_loop_stays_responsive_while_profile_lock_held(self, monkeypatch):
        """GET /api/skills must neither block on _SKILLS_PROFILE_LOCK (P-198)
        nor stall the asyncio event loop while scanning skills off-thread."""
        try:
            import httpx
        except ImportError:
            pytest.skip("httpx not installed")
        from hermes_cli import web_server
        import tools.skills_tool as skills_tool_mod

        release_lock = threading.Event()
        lock_acquired = threading.Event()
        scan_entered = threading.Event()
        release_scan = threading.Event()
        real_find_all = skills_tool_mod.find_all_skills

        def _gated_find_all(*args, **kwargs):
            scan_entered.set()
            release_scan.wait(5.0)
            return real_find_all(*args, **kwargs)

        monkeypatch.setattr(skills_tool_mod, "find_all_skills", _gated_find_all)

        def _holder():
            with _web_server_profiles._SKILLS_PROFILE_LOCK:
                lock_acquired.set()
                release_lock.wait(10.0)

        async def _scenario():
            holder = threading.Thread(target=_holder)
            holder.start()
            loop = asyncio.get_running_loop()
            assert await loop.run_in_executor(None, lock_acquired.wait, 5), (
                "holder thread never acquired _SKILLS_PROFILE_LOCK"
            )

            ticks = 0
            transport = httpx.ASGITransport(app=web_server.app)
            try:
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver"
                ) as client:
                    client.headers[web_server._SESSION_HEADER_NAME] = (
                        web_server._SESSION_TOKEN
                    )
                    req_task = asyncio.create_task(client.get("/api/skills"))
                    entered = await loop.run_in_executor(None, scan_entered.wait, 2.0)
                    assert entered, "GET /api/skills blocked behind _SKILLS_PROFILE_LOCK"
                    for _ in range(10):
                        await asyncio.sleep(0)
                        ticks += 1
                    release_scan.set()
                    resp = await asyncio.wait_for(req_task, timeout=5.0)
                    assert not release_lock.is_set()
            finally:
                release_scan.set()
                release_lock.set()
                holder.join()

            assert resp.status_code == 200
            return ticks

        ticks = asyncio.run(_scenario())
        assert ticks >= 10


class TestConfigMutationLock:
    """Off-loop read-modify-write handlers must not lose concurrent updates.

    config.py's _CONFIG_LOCK covers each load/save individually; the span
    between them is serialized by config_backend.CONFIG_MUTATION_LOCK. Two
    concurrent writers touching DIFFERENT keys must both survive."""

    @pytest.fixture(autouse=True)
    def _home(self, _isolate_hermes_home):
        pass

    def test_concurrent_distinct_updates_both_survive(self):
        try:
            from starlette.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi/starlette not installed")
        from hermes_cli import web_server
        from hermes_cli.config import load_config

        client = TestClient(web_server.app)
        client.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN

        # Race the two handlers' load→mutate→save spans. This is probabilistic,
        # not deterministically gated: the slow save_config below widens the
        # unserialized race window to ~150ms so a lost update is near-certain
        # without CONFIG_MUTATION_LOCK, while remaining impossible with it.
        results = []

        def _put_theme():
            resp = client.put("/api/dashboard/theme", json={"name": "midnight"})
            results.append(("theme", resp.status_code))

        def _put_font():
            resp = client.put("/api/dashboard/font", json={"font": "jetbrains-mono"})
            results.append(("font", resp.status_code))

        # Widen the race window: make save_config slow so an unserialized
        # interleave is near-certain, not just possible.
        real_save = _cfg_mod.save_config

        def _slow_save(cfg, **kwargs):
            time.sleep(0.15)
            return real_save(cfg, **kwargs)

        threads = []
        try:
            _cfg_mod.save_config = _slow_save
            threads = [
                threading.Thread(target=_put_theme),
                threading.Thread(target=_put_font),
            ]
            for t in threads:
                t.start()
        finally:
            for t in threads:
                t.join()
            _cfg_mod.save_config = real_save

        assert all(code == 200 for _, code in results), results
        cfg = load_config()
        dashboard = cfg.get("dashboard") or {}
        # Both writes must be present — a lost update drops exactly one.
        assert dashboard.get("theme") == "midnight", (
            "theme write lost to a concurrent font write — "
            "read-modify-write span is not serialized"
        )
        assert dashboard.get("font") == "jetbrains-mono", (
            "font write lost to a concurrent theme write — "
            "read-modify-write span is not serialized"
        )

    def test_plugin_providers_put_serialized_against_other_writers(self):
        """PUT /api/dashboard/plugin-providers does config RMW through
        plugins_cmd._save_context_engine — it must hold the same
        CONFIG_MUTATION_LOCK as every other config writer, or a concurrent
        locked writer's update gets erased by its stale save."""
        try:
            from starlette.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi/starlette not installed")
        from hermes_cli import config as config_mod
        from hermes_cli import web_server
        from hermes_cli.config import load_config

        client = TestClient(web_server.app)
        client.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN

        results = []

        def _put_engine():
            resp = client.put(
                "/api/dashboard/plugin-providers", json={"context_engine": "builtin"}
            )
            results.append(("engine", resp.status_code))

        def _put_theme():
            resp = client.put("/api/dashboard/theme", json={"name": "midnight"})
            results.append(("theme", resp.status_code))

        # Slow down the engine writer's save (resolved at call time from
        # hermes_cli.config by _save_context_engine's function-local import)
        # so an unserialized theme write can land inside its RMW span and be
        # erased by the stale save. With the mutation lock the whole span is
        # serialized and both writes survive.
        real_save = config_mod.save_config

        def _slow_save(cfg, **kwargs):
            time.sleep(0.15)
            return real_save(cfg, **kwargs)

        threads = []
        try:
            config_mod.save_config = _slow_save
            t_engine = threading.Thread(target=_put_engine)
            t_theme = threading.Thread(target=_put_theme)
            threads = [t_engine, t_theme]
            t_engine.start()
            time.sleep(0.05)  # let the engine writer enter its RMW span first
            t_theme.start()
        finally:
            for t in threads:
                t.join()
            config_mod.save_config = real_save

        assert all(code == 200 for _, code in results), results
        cfg = load_config()
        assert (cfg.get("context") or {}).get("engine") == "builtin", (
            "context.engine write lost — plugin-providers RMW not serialized"
        )
        assert (cfg.get("dashboard") or {}).get("theme") == "midnight", (
            "theme write lost to a concurrent plugin-providers write — "
            "PUT /api/dashboard/plugin-providers is not holding "
            "CONFIG_MUTATION_LOCK around its read-modify-write span"
        )
