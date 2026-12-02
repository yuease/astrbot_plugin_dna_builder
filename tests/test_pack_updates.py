"""数据包更新回归测试，无需联网或安装 AstrBot。

运行：python -m unittest discover -s tests -p 'test_pack_updates.py' -v
"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import sys
import tempfile
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
import msgpack

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dna.client import DnaClient, DnaError
from dna.gateway import DnaGateway
from dna.pack import DnaPack


def package(
    version: str, *, module_payloads: dict[str, dict | bytes] | None = None, **manifest_fields
) -> bytes:
    if module_payloads is None:
        module_payloads = {"char.data": {"default": [{"id": 1, "name": version}]}}
    declarations = {
        key: {"exports": list(value) if isinstance(value, dict) else ["default"]}
        for key, value in module_payloads.items()
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps({
            "version": version,
            "builtAt": "2026-10-22T00:00:00Z",
            "modules": declarations,
            **manifest_fields,
        }))
        for key, value in module_payloads.items():
            raw = value if isinstance(value, bytes) else msgpack.packb(value, use_bin_type=True)
            archive.writestr(f"modules/{key}.msgpack", raw)
    return buffer.getvalue()


class PackUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.pack = DnaPack(self.temp.name)
        self.requests = []
        self.response_status = 200
        self.block = None
        self.download_started = None
        self.pack._http = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        self.gateway = DnaGateway(DnaClient(), self.pack)
        self.addAsyncCleanup(self.gateway.aclose)
        self.seed_old_pack()

    def seed_old_pack(self):
        self.pack.version = "old"
        self.pack.zip_path.write_bytes(package("old"))
        self.pack.checked_at = time.time() - 13 * 3600
        (Path(self.temp.name) / "state.json").write_text(json.dumps({
            "version": "old", "checkedAt": self.pack.checked_at,
        }), encoding="utf-8")

    def clear_old_pack(self):
        self.pack.zip_path.unlink()
        (Path(self.temp.name) / "state.json").unlink()
        self.pack._load_state()

    async def respond(self, request):
        self.requests.append(request.url.path)
        if request.url.path.endswith("versions.json"):
            return httpx.Response(self.response_status, json=[{
                "version": "new", "packageFile": "new.zip",
            }])
        if self.block is not None:
            self.download_started.set()
            await self.block.wait()
        return httpx.Response(200, content=package("new"))

    async def finish_update(self):
        self.assertIsNotNone(self.gateway._warm_task)
        await asyncio.wait_for(self.gateway._warm_task, timeout=2)

    async def test_startup_updates_existing_stale_pack(self):
        self.gateway.start_warmup()
        self.gateway.start_warmup()
        await self.finish_update()
        self.assertEqual(self.pack.version, "new")
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(self.pack.is_ready())
        await self.gateway.modules()
        self.assertEqual(len(self.requests), 2)

    async def test_queries_keep_working_while_update_downloads(self):
        for mode in ("auto", "pack"):
            with self.subTest(mode=mode):
                (Path(self.temp.name) / "new.zip").unlink(missing_ok=True)
                self.seed_old_pack()
                self.pack._load_state()
                self.gateway.mode = mode
                self.block = asyncio.Event()
                self.download_started = asyncio.Event()
                self.gateway.start_warmup()
                try:
                    await asyncio.wait_for(self.download_started.wait(), timeout=2)
                    row = await asyncio.wait_for(self.gateway.record("char", "1"), timeout=2)
                    self.assertEqual(row["data"]["name"], "old")
                    self.assertEqual(self.pack.version, "old")
                    self.assertFalse(self.gateway._warm_task.done())
                finally:
                    self.block.set()
                await self.finish_update()
                self.assertEqual(self.pack.version, "new")
                row = await self.gateway.record("char", "1")
                self.assertEqual(row["data"]["name"], "new")

    async def test_fresh_pack_does_not_request_network(self):
        self.pack.checked_at = time.time()
        await self.gateway.modules()
        self.assertIsNone(self.gateway._warm_task)
        self.assertEqual(self.requests, [])

    async def test_disabled_checks_allow_manual_update(self):
        self.pack.refresh_hours = 0
        self.gateway.start_warmup()
        self.assertIsNone(self.gateway._refresh_task)
        self.assertIsNone(self.gateway._warm_task)
        self.gateway.start_warmup(force=True)
        await self.finish_update()
        self.assertEqual(self.pack.version, "new")

    async def test_disabled_checks_still_allow_first_download(self):
        await self.pack.aclose()
        self.clear_old_pack()
        self.pack.refresh_hours = 0
        self.pack._http = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        self.gateway.start_warmup()
        await self.finish_update()
        self.assertEqual(self.pack.version, "new")

    async def test_failed_check_keeps_old_pack_and_is_throttled(self):
        self.response_status = 503
        self.gateway.start_warmup()
        await self.finish_update()
        self.assertEqual(self.pack.version, "old")
        self.assertIn("503", self.pack.last_error)
        await self.gateway.modules()
        self.assertEqual(len(self.requests), 1)
        state = json.loads((Path(self.temp.name) / "state.json").read_text())
        self.assertGreater(state["checkedAt"], time.time() - 10)
        self.response_status = 200
        self.gateway.start_warmup(force=True)
        await self.finish_update()
        self.assertEqual(self.pack.version, "new")
        self.assertEqual(self.pack.last_error, "")

    async def test_bad_download_keeps_old_pack(self):
        self.pack._download = AsyncMock(side_effect=DnaError("download failed"))
        self.assertTrue(await self.pack.ensure())
        self.assertEqual(self.pack.version, "old")
        self.assertTrue(self.pack.is_ready())
        self.assertIn("下载数据包 vnew", self.pack.last_error)
        self.assertIn("DnaError: download failed", self.pack.last_error)

    async def test_invalid_candidate_keeps_old_records_through_restart(self):
        malformed = io.BytesIO()
        with zipfile.ZipFile(malformed, "w") as archive:
            archive.writestr("manifest.json", "[]")
        for body, error in (
            (malformed.getvalue(), "manifest 必须是对象"),
            (package("new", module_payloads={}, modules={"char.data": {"exports": ["default"]}}),
             "缺少声明的模块"),
            (package("different"), "版本与版本清单不一致"),
            (package("new", module_payloads={"char.data": {"default": []}}), "没有可实际查询的记录"),
        ):
            with self.subTest(error=error):
                current = await self.pack.record("char", "1")
                self.assertEqual(current["data"]["name"], "old")
                self.pack._download = AsyncMock(side_effect=lambda _url, path: path.write_bytes(body))
                self.assertTrue(await self.pack.ensure(force=True))
                self.assertIn(error, self.pack.last_error)
                self.assertEqual(await self.pack.record("char", "1"), current)
                reloaded = DnaPack(self.temp.name)
                self.assertEqual(await reloaded.record("char", "1"), current)
                self.assertFalse((Path(self.temp.name) / "new.zip").exists())
                self.assertEqual(list(Path(self.temp.name).glob("*.part")), [])

    async def test_empty_unexpected_error_is_logged_and_persisted(self):
        self.pack._fetch_versions = AsyncMock(side_effect=AssertionError())
        self.gateway._log = Mock()
        self.gateway.start_warmup()
        await self.finish_update()
        self.assertIn("获取版本清单失败", self.pack.last_error)
        self.assertIn("AssertionError", self.pack.last_error)
        self.assertEqual(self.pack.version, "old")
        self.gateway._log.exception.assert_called_once()
        reloaded = DnaPack(self.temp.name)
        self.assertEqual(reloaded.last_error, self.pack.last_error)
        self.addAsyncCleanup(reloaded.aclose)

    async def test_failed_update_retries_after_five_minutes(self):
        self.pack.last_error = "previous failure"
        self.pack.checked_at = time.time() - 301
        self.assertTrue(self.pack.needs_update())
        self.pack.checked_at = time.time() - 299
        self.assertFalse(self.pack.needs_update())
        self.pack.refresh_hours = 0
        self.pack.checked_at = 0
        self.assertFalse(self.pack.needs_update())

    async def test_empty_http_error_still_has_a_visible_type(self):
        self.pack._download = AsyncMock(side_effect=httpx.ReadTimeout(""))
        await self.pack.ensure()
        self.assertIn("ReadTimeout", self.pack.last_error)
        self.assertTrue(self.pack.is_ready())

    async def test_transient_version_request_failure_is_retried(self):
        attempts = 0

        async def respond(request):
            nonlocal attempts
            if request.url.path.endswith("versions.json"):
                attempts += 1
                if attempts < 3:
                    raise httpx.ConnectError("")
            return await self.respond(request)

        await self.pack._http.aclose()
        self.pack._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with patch("dna.pack.asyncio.sleep", new_callable=AsyncMock):
            await self.pack.ensure()
        self.assertEqual(attempts, 3)
        self.assertEqual(self.pack.version, "new")

    async def test_proxy_is_applied_to_http_client(self):
        await self.pack.aclose()
        self.pack.proxy = "http://127.0.0.1:7890"
        with patch("dna.pack.httpx.AsyncClient") as client:
            await self.pack._client()
            self.assertEqual(client.call_args.kwargs["proxy"], self.pack.proxy)
        self.pack._http = None

    async def test_interrupted_stream_falls_back_to_complete_ranges(self):
        data = package("new")

        class BrokenStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield data[:10]
                raise httpx.RemoteProtocolError("interrupted download")

        def respond(request):
            byte_range = request.headers.get("range")
            if byte_range is None:
                return httpx.Response(200, stream=BrokenStream())
            start, end = map(int, byte_range.removeprefix("bytes=").split("-"))
            return httpx.Response(206, content=data[start:end + 1], headers={
                "Content-Range": f"bytes {start}-{end}/{len(data)}",
            })

        await self.pack._http.aclose()
        self.pack._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        target = Path(self.temp.name) / "download.zip"
        self.assertEqual(await self.pack._download("https://test/new.zip", target), len(data))
        self.assertEqual(target.read_bytes(), data)

    async def test_truncated_or_wrong_range_is_rejected(self):
        for headers, data in (
            ({"Content-Range": "bytes 0-9/10"}, b"short"),
            ({"Content-Range": "bytes 1-10/10"}, b"0123456789"),
        ):
            with self.subTest(headers=headers):
                def respond(request):
                    if request.headers["range"] == "bytes=0-0":
                        return httpx.Response(206, content=b"0", headers={
                            "Content-Range": "bytes 0-0/10",
                        })
                    return httpx.Response(206, content=data, headers=headers)

                await self.pack._http.aclose()
                self.pack._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
                with self.assertRaises(DnaError):
                    await self.pack._download_ranged(
                        "https://test/new.zip", Path(self.temp.name) / "download.part"
                    )

    async def test_transient_range_failure_is_retried(self):
        attempts = 0

        def respond(request):
            nonlocal attempts
            if request.headers["range"] == "bytes=0-0":
                return httpx.Response(206, content=b"0", headers={
                    "Content-Range": "bytes 0-0/10",
                })
            attempts += 1
            if attempts == 1:
                raise httpx.RemoteProtocolError("connection interrupted")
            return httpx.Response(206, content=b"0123456789", headers={
                "Content-Range": "bytes 0-9/10",
            })

        await self.pack._http.aclose()
        self.pack._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with patch("dna.pack.asyncio.sleep", new_callable=AsyncMock):
            size = await self.pack._download_ranged(
                "https://test/new.zip", Path(self.temp.name) / "download.part"
            )
        self.assertEqual(size, 10)
        self.assertEqual(attempts, 2)

    async def test_error_clears_when_same_version_check_succeeds(self):
        await self.pack.ensure()
        self.pack.last_error = "previous failure"
        await self.pack.ensure(force=True)
        self.assertEqual(self.pack.last_error, "")
        self.assertEqual(self.requests.count("/data-pack/new.zip"), 1)

    async def test_timer_updates_without_queries(self):
        self.pack.checked_at = time.time()
        tick = asyncio.Event()
        sleeping = asyncio.Event()

        async def sleep(_seconds):
            sleeping.set()
            await tick.wait()
            tick.clear()

        with patch("dna.gateway.asyncio.sleep", sleep):
            self.gateway.start_warmup()
            await asyncio.wait_for(sleeping.wait(), timeout=2)
            self.pack.checked_at = 0
            tick.set()
            # 等待后台 HTTP 请求，未发起任何查询。
            for _ in range(20):
                await self.yield_loop()
                if self.gateway._warm_task is not None:
                    break
            await self.finish_update()
            self.assertEqual(self.pack.version, "new")

    async def yield_loop(self):
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        loop.call_soon(future.set_result, None)
        await future

    async def test_shutdown_awaits_timer_and_download_cancellation(self):
        entered = asyncio.Event()
        block = asyncio.Event()
        root = Path(self.temp.name)
        original_state = (root / "state.json").read_bytes()
        checked_at = self.pack.checked_at

        class DownloadStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"\x00" * (1 << 20)
                entered.set()
                await block.wait()

        async def respond(request):
            if request.url.path.endswith("versions.json"):
                return await self.respond(request)
            return httpx.Response(200, stream=DownloadStream())

        await self.pack._http.aclose()
        self.pack._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.gateway.start_warmup()
        await asyncio.wait_for(entered.wait(), timeout=2)
        parts = list(root.glob("*.part"))
        self.assertEqual(len(parts), 1)
        self.assertGreater(parts[0].stat().st_size, 0)
        tasks = (self.gateway._refresh_task, self.gateway._warm_task)
        await self.gateway.aclose()
        self.assertTrue(all(task.done() for task in tasks))
        self.assertEqual(self.pack.checked_at, checked_at)
        self.assertEqual((root / "state.json").read_bytes(), original_state)
        self.assertEqual(self.pack.update_stage, "")
        self.assertEqual(list(root.glob("*.part")), [])

    async def test_api_mode_never_starts_pack_tasks(self):
        self.gateway.mode = "api"
        self.gateway.start_warmup(force=True)
        self.assertIsNone(self.gateway._warm_task)
        self.assertIsNone(self.gateway._refresh_task)

    async def test_missing_pack_download_failure_is_reported(self):
        await self.pack.aclose()
        self.clear_old_pack()
        self.pack._http = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        self.response_status = 503
        with self.assertRaises(DnaError):
            await self.pack.ensure()
        self.assertIn("503", self.pack.last_error)


class PluginUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def test_zero_config_and_manual_command(self):
        import import_check

        try:
            import_check.install_astrbot_stubs()
        except ImportError as exc:
            self.skipTest(f"工具层依赖未安装：{exc}")
        package_name = import_check.PACKAGE_NAME
        plugin_package = types.ModuleType(package_name)
        plugin_package.__path__ = [str(import_check.PLUGIN_DIR)]
        sys.modules.setdefault(package_name, plugin_package)
        module = importlib.import_module(f"{package_name}.main")
        with tempfile.TemporaryDirectory() as cache, patch.object(
            module.DnaBuilderPlugin, "_pack_cache_dir", return_value=Path(cache)
        ):
            plugin = module.DnaBuilderPlugin(import_check.FakeContext(), {
                "pack_refresh_hours": 0, "enable_llm_tools": False,
                "proxy": "http://127.0.0.1:7890",
            })
            self.addAsyncCleanup(plugin.terminate)
            self.assertEqual(plugin.pack.refresh_hours, 0)
            self.assertEqual(plugin.pack.proxy, plugin.api.proxy)
            with patch.object(plugin.client, "start_warmup") as warmup:
                text = await plugin._handle("数据包 更新")
                self.assertIn("数据源模式", text)
                self.assertEqual(warmup.call_args_list[0].kwargs, {"force": True})


if __name__ == "__main__":
    unittest.main()
