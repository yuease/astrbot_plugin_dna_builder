"""审计修复的离线回归测试。网络边界全部使用内存响应。"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import httpx

from test_pack_updates import package

from dna import render, story
from dna.client import DnaClient, DnaError, Q_RECORD, clip, public_error
from dna.gateway import DnaGateway
from dna.pack import STATE_IO_ATTEMPTS, DnaPack
from dna.store import LocalDataset, normalize


def seed(
    directory: Path, version: str, *, previous: str = "", body: bytes | None = None
):
    (directory / f"{version}.zip").write_bytes(
        body if body is not None else package(version)
    )
    state = {"version": version, "previousVersion": previous, "checkedAt": time.time()}
    (directory / "state.json").write_text(json.dumps(state), encoding="utf-8")
    return state


class Stream(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self.chunks = chunks
        self.read = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read += 1
            yield chunk

    async def aclose(self):
        self.closed = True


class PackAuditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state.json"

    def transport(self, pack, handler):
        pack._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(pack._http.aclose)

    def updates(self, pack, version, body=None):
        def respond(request):
            if request.url.path.endswith("versions.json"):
                return httpx.Response(200, json=[{"version": version}])
            return httpx.Response(
                200, content=body if body is not None else package(version)
            )

        self.transport(pack, respond)

    async def test_remote_names_and_local_paths_stay_in_cache(self):
        root = self.root / "cache"
        root.mkdir()
        seed(root, "old")
        sentinel = self.root / "outside.zip"
        sentinel.write_bytes(b"outside")
        pack = DnaPack(root)

        for entry in (
            {"version": "../outside"},
            {"version": r"X:\outside"},
            {"version": "old..new"},
            {"version": "x" * 65},
            {"version": "LPT1"},
            {"version": "new", "packageFile": "https://other.example/raw.zip"},
            {"version": "new", "packageFile": "/raw.zip"},
            {"version": "new", "packageFile": r"\raw.zip"},
            {"version": "new", "packageFile": "sub/../raw.zip"},
            {"version": "new", "packageFile": "%2fraw.zip"},
        ):
            with self.subTest(entry=entry):
                handler = Mock(return_value=httpx.Response(200, json=[entry]))
                self.transport(pack, handler)
                self.assertTrue(await pack.ensure(force=True))
                self.assertTrue(pack.last_error)
                self.assertEqual(handler.call_count, 1)
                self.assertEqual(sentinel.read_bytes(), b"outside")
                self.assertEqual(
                    await pack.record("char", "1", ["name"]),
                    {
                        "key": "1",
                        "data": {"name": "old"},
                    },
                )
        with self.assertRaises(DnaError):
            pack._safe_path(sentinel)
        pack.version = "../outside"
        with self.assertRaises(DnaError):
            _ = pack.zip_path

    async def test_relative_subpaths_quoted_and_redirects_do_not_escape_base(self):
        pack = DnaPack(self.root, base_url="https://local.example/data")
        requests = []

        def respond(request):
            requests.append(str(request.url))
            if request.url.path.endswith("versions.json"):
                return httpx.Response(
                    200, json=[{"version": "new", "packageFile": "发布/包 1.zip"}]
                )
            return httpx.Response(
                302, headers={"location": "https://other.example/private"}
            )

        self.transport(pack, respond)
        with self.assertRaisesRegex(DnaError, "HTTP 302"):
            await pack.ensure()
        self.assertEqual(
            requests,
            [
                "https://local.example/data/versions.json",
                "https://local.example/data/%E5%8F%91%E5%B8%83/%E5%8C%85%201.zip",
            ],
        )

    def test_external_cache_symlink_resolution_is_rejected(self):
        cache = self.root / "cache"
        cache.mkdir()
        target = self.root / "outside.zip"
        target.write_bytes(b"outside")
        link = cache / "new.zip"
        pack = DnaPack(cache)
        try:
            link.symlink_to(target)
        except (NotImplementedError, OSError):
            # Windows 普通进程可能没有创建符号链接的权限。
            resolve = Path.resolve
            with patch.object(
                Path, "resolve", lambda path: target if path == link else resolve(path)
            ):
                with self.assertRaises(DnaError):
                    pack._version_path("new")
        else:
            with self.assertRaises(DnaError):
                pack._version_path("new")
        self.assertEqual(target.read_bytes(), b"outside")

    async def test_header_and_stream_limits_prevent_range_fallback_and_remove_part(
        self,
    ):
        for headers, chunks, expected_reads in (
            ({"Content-Length": "9"}, (b"x",), 0),
            ({"Content-Length": "invalid"}, (b"12345678", b"x", b"unread"), 2),
        ):
            with self.subTest(headers=headers):
                pack = DnaPack(self.root)
                pack.max_bytes = 8
                body = Stream(*chunks)
                requests = []

                def respond(request):
                    requests.append(request)
                    if request.url.path.endswith("versions.json"):
                        return httpx.Response(200, json=[{"version": "new"}])
                    return httpx.Response(200, headers=headers, stream=body)

                self.transport(pack, respond)
                with self.assertRaisesRegex(DnaError, "数据包体积.*超过上限"):
                    await pack.ensure(force=True)
                self.assertEqual(body.read, expected_reads)
                self.assertTrue(body.closed)
                self.assertEqual(len(requests), 2)
                self.assertEqual(list(self.root.glob("*.part")), [])
                self.assertFalse((self.root / "new.zip").exists())

    async def test_versions_body_is_bounded_during_streaming(self):
        pack = DnaPack(self.root)
        body = Stream(b" " * (2 << 20), b"x", b"unread")
        handler = Mock(return_value=httpx.Response(200, stream=body))
        self.transport(pack, handler)
        with self.assertRaisesRegex(DnaError, "版本列表超过上限"):
            await pack.ensure()
        self.assertEqual(body.read, 2)
        self.assertEqual(handler.call_count, 1)

    async def test_range_nonpartial_probe_keeps_original_http_error(self):
        pack = DnaPack(self.root)
        ignored = Stream(b"x" * (128 << 10))

        def respond(request):
            if "range" not in request.headers:
                raise httpx.ReadTimeout("original full download failure")
            return httpx.Response(200, stream=ignored)

        self.transport(pack, respond)
        with self.assertRaisesRegex(
            DnaError, "ReadTimeout: original full download failure"
        ):
            await pack._download(
                "https://local.example/new.zip", self.root / "download.part"
            )
        self.assertEqual(ignored.read, 0)
        self.assertTrue(ignored.closed)

    async def test_range_total_probe_and_chunk_have_separate_limits(self):
        for kind in ("total", "probe", "chunk", "ignored chunk"):
            with self.subTest(kind=kind):
                pack = DnaPack(self.root)
                pack.max_bytes = 16
                probe = Stream(b"0")
                chunk = Stream(b"0" * 10, b"x", b"unread")
                if kind == "probe":
                    probe = Stream(b"0" * (64 << 10), b"x", b"unread")

                def respond(request):
                    if request.headers["range"] == "bytes=0-0":
                        return httpx.Response(
                            206,
                            headers={
                                "Content-Range": f"bytes 0-0/{17 if kind == 'total' else 10}"
                            },
                            stream=probe,
                        )
                    return httpx.Response(
                        200 if kind == "ignored chunk" else 206,
                        headers={"Content-Range": "bytes 0-9/10"},
                        stream=chunk,
                    )

                self.transport(pack, respond)
                with self.assertRaises(DnaError):
                    await pack._download_ranged(
                        "https://local.example/new.zip", self.root / "download.part"
                    )
                self.assertEqual(probe.read, {"total": 0, "probe": 2}.get(kind, 1))
                self.assertEqual(chunk.read, 2 if kind == "chunk" else 0)

    def test_zip_bounds_check_member_count_size_total_and_actual_reads(self):
        pack = DnaPack(self.root)
        path = self.root / "new.zip"
        path.write_bytes(package("new"))
        declared_count = bytearray(path.read_bytes())
        counts_offset = declared_count.rindex(b"PK\x05\x06") + 8
        declared_count[counts_offset : counts_offset + 4] = b"\x01\x00\x01\x00"
        path.write_bytes(declared_count)
        with (
            patch("dna.pack.ZIP_MEMBER_LIMIT", 1),
            patch.object(pack, "_member_infos") as members,
        ):
            with self.assertRaisesRegex(DnaError, "成员数"):
                pack._candidate(path, "new")
            members.assert_not_called()
        path.write_bytes(package("new"))
        with (
            patch("dna.pack.MANIFEST_LIMIT", 16),
            self.assertRaisesRegex(DnaError, "manifest.json"),
        ):
            pack._candidate(path, "new")
        with patch.object(
            pack,
            "_member_limit",
            side_effect=lambda name: 1024 if name == "manifest.json" else 8,
        ):
            with self.assertRaisesRegex(DnaError, "char.data.msgpack"):
                pack._candidate(path, "new")
        with zipfile.ZipFile(path) as archive:
            total = sum(info.file_size for info in archive.infolist())
        with patch.object(
            DnaPack,
            "_zip_total_limit",
            new_callable=PropertyMock,
            return_value=total - 1,
        ):
            with self.assertRaisesRegex(DnaError, "累计解压"):
                pack._candidate(path, "new")

        info = zipfile.ZipInfo("modules/test.msgpack")
        info.file_size = 1
        mock_archive = Mock()
        reader = io.BytesIO(b"secret" * 10)
        mock_archive.open.return_value = reader
        with self.assertRaisesRegex(DnaError, "超过解压上限"):
            pack._read_member(mock_archive, info, 5)
        mock_archive.open.assert_called_once_with(info)
        self.assertTrue(reader.closed)

    async def test_existing_invalid_target_is_not_deleted_or_replaced(self):
        seed(self.root, "old")
        target = self.root / "new.zip"
        raw = package("mismatch")
        target.write_bytes(raw)
        pack = DnaPack(self.root)
        for response, message in (
            (httpx.Response(503), "HTTP 503"),
            (httpx.Response(200, content=package("mismatch")), "版本与版本清单不一致"),
        ):
            with self.subTest(message=message):
                handler = Mock(
                    side_effect=[
                        httpx.Response(200, json=[{"version": "new"}]),
                        response,
                    ]
                )
                self.transport(pack, handler)
                self.assertTrue(await pack.ensure(force=True))
                self.assertIn(message, pack.last_error)
                self.assertEqual(target.read_bytes(), raw)
                self.assertEqual(handler.call_count, 2)
                self.assertFalse(list(self.root.glob("*.part")))
                self.assertEqual(
                    (await pack.record("char", "1"))["data"]["name"], "old"
                )

    async def test_existing_invalid_target_is_repaired_after_valid_download(self):
        seed(self.root, "old")
        target = self.root / "new.zip"
        original = b"truncated"
        target.write_bytes(original)
        pack = DnaPack(self.root)
        replacement = package("new")
        requests = []

        def respond(request):
            requests.append(request.url.path)
            if request.url.path.endswith("versions.json"):
                return httpx.Response(200, json=[{"version": "new"}])
            self.assertEqual(target.read_bytes(), original)
            return httpx.Response(200, content=replacement)

        self.transport(pack, respond)
        self.assertTrue(await pack.ensure(force=True))
        self.assertEqual(len(requests), 2)
        self.assertEqual(target.read_bytes(), replacement)
        self.assertEqual((await pack.record("char", "1"))["data"]["name"], "new")
        self.assertEqual(pack.previous_version, "old")
        self.assertFalse(list(self.root.glob("*.part")))

    async def test_atomically_stored_previous_version_and_history_cleanup(self):
        seed(self.root, "old")
        extra = self.root / "oldest.zip"
        extra.write_bytes(package("oldest"))
        locked = self.root / "in-use.zip"
        locked.write_bytes(package("in-use"))
        pack = DnaPack(self.root)
        self.updates(pack, "new")
        unlink = Path.unlink

        def unlink_with_busy_history(path, *args, **kwargs):
            if path == locked:
                raise PermissionError("busy")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", unlink_with_busy_history):
            self.assertTrue(await pack.ensure(force=True))
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual((state["version"], state["previousVersion"]), ("new", "old"))
        self.assertEqual(
            {p.name for p in self.root.glob("*.zip")},
            {"new.zip", "old.zip", "in-use.zip"},
        )
        self.assertEqual(list(self.root.glob("state.*.tmp")), [])
        # Windows 上读取结束后也应可删除旧包，验证没有常驻 ZIP 句柄。
        (self.root / "new.zip").unlink()
        recovered = DnaPack(self.root)
        self.assertEqual(recovered.version, "old")
        self.assertEqual((await recovered.record("char", "1"))["data"]["name"], "old")

    async def test_state_write_failure_keeps_old_snapshot_and_cleans_unique_temps(self):
        seed(self.root, "old")
        original_state = self.state.read_bytes()
        pack = DnaPack(self.root)
        old = await pack.record("char", "1")
        self.updates(pack, "new")
        replace = os.replace
        writes = []

        def fail_state_replace(src, dest):
            if Path(dest) == self.state:
                writes.append(Path(src))
                raise PermissionError("cannot publish state")
            return replace(src, dest)

        with patch("dna.pack.os.replace", side_effect=fail_state_replace):
            self.assertTrue(await pack.ensure(force=True))
        self.assertEqual(len(writes), 2 * STATE_IO_ATTEMPTS)
        self.assertEqual(len(set(writes)), 2)
        self.assertIn("写入状态失败", pack.last_error)
        self.assertEqual(await pack.record("char", "1"), old)
        self.assertEqual(await DnaPack(self.root).record("char", "1"), old)
        self.assertEqual(self.state.read_bytes(), original_state)
        self.assertFalse((self.root / "new.zip").exists())
        self.assertFalse(
            list(self.root.glob("*.part")) + list(self.root.glob("state.*.tmp"))
        )

    async def test_corrupt_state_and_archives_recover_to_previous(self):
        self.state.write_text("[]", encoding="utf-8")
        self.assertFalse(DnaPack(self.root).is_ready())
        (self.root / "old.zip").write_bytes(package("old"))
        for version, checked in (("../bad", "NaN"), ("new", "inf"), ("new", [])):
            with self.subTest(version=version, checked=checked):
                (self.root / "new.zip").write_bytes(b"broken zip")
                self.state.write_text(
                    json.dumps(
                        {
                            "version": version,
                            "previousVersion": "old",
                            "checkedAt": checked,
                        }
                    ),
                    encoding="utf-8",
                )
                pack = DnaPack(self.root)
                self.assertEqual(pack.version, "old")
                self.assertEqual(pack.checked_at, 0.0)
                self.assertEqual(
                    (await pack.record("char", "1"))["data"]["name"], "old"
                )
        seed(
            self.root,
            "new",
            previous="old",
            body=package("new", module_payloads={"char.data": b"\xc1"}),
        )
        pack = DnaPack(self.root)
        self.assertEqual((await pack.record("char", "1"))["data"]["name"], "old")
        self.assertEqual(pack.version, "old")

    def test_future_checked_time_expires_in_state_and_after_clock_rollback(self):
        seed(self.root, "old")
        clock = time.time()
        self.state.write_text(
            json.dumps({"version": "old", "checkedAt": clock + 3600}),
            encoding="utf-8",
        )
        pack = DnaPack(self.root)
        self.assertEqual(pack.checked_at, 0.0)
        self.assertTrue(pack.needs_update())
        self.state.write_text(
            json.dumps(
                {
                    "version": "old",
                    "checkedAt": clock + 30,
                    "lastError": "previous error",
                }
            ),
            encoding="utf-8",
        )
        pack._load_state()
        self.assertEqual(pack.checked_at, clock + 30)
        self.assertTrue(pack.needs_update())

    def test_state_permission_error_read_is_retried_and_bounded(self):
        expected = seed(self.root, "old")
        read = Path.read_text
        failures = 0

        def temporarily_locked(path, *args, **kwargs):
            nonlocal failures
            if path == self.state and failures < 2:
                failures += 1
                raise PermissionError("state temporarily locked")
            return read(path, *args, **kwargs)

        with patch.object(Path, "read_text", temporarily_locked):
            pack = DnaPack(self.root)
        self.assertEqual(failures, 2)
        self.assertEqual(pack.checked_at, expected["checkedAt"])
        with patch.object(
            Path, "read_text", side_effect=PermissionError("busy")
        ) as locked:
            with self.assertRaises(PermissionError):
                pack._read_state()
        self.assertEqual(locked.call_count, STATE_IO_ATTEMPTS)

    def test_state_replace_retries_permission_errors_and_honors_cancellation(self):
        original = seed(self.root, "old")
        pack = DnaPack(self.root)
        state = {**original, "lastError": "test"}
        cancelled = threading.Event()
        replace = os.replace
        efforts = []

        def retry_then_save(source, destination):
            efforts.append(source)
            if len(efforts) < 3:
                raise PermissionError("temporary sharing violation")
            return replace(source, destination)

        with patch("dna.pack.os.replace", side_effect=retry_then_save):
            self.assertTrue(pack._save_state(state, cancelled))
        self.assertEqual(len(efforts), 3)
        self.assertEqual(len(set(efforts)), 1)
        self.assertEqual(json.loads(self.state.read_bytes()), state)

        def cancel_during_replace(*_args):
            cancelled.set()
            raise PermissionError("temporary sharing violation")

        with patch(
            "dna.pack.os.replace", side_effect=cancel_during_replace
        ) as replace_attempt:
            self.assertFalse(pack._save_state(original, cancelled))
        replace_attempt.assert_called_once()
        self.assertEqual(json.loads(self.state.read_bytes()), state)
        self.assertFalse(list(self.root.glob("state.*.tmp")))

    async def test_old_temporary_files_are_cleaned_at_startup_and_commit(self):
        seed(self.root, "old")

        def temporary(name, age):
            path = self.root / name
            path.write_bytes(b"tmp")
            stamp = time.time() - age
            os.utime(path, (stamp, stamp))
            return path

        stale_startup = [
            temporary("abandoned.part", 4400),
            temporary("state.abandoned.tmp", 4400),
        ]
        kept = [
            temporary("active.part", 0),
            temporary("state.active.tmp", 0),
            temporary("within-configured-timeout.part", 3900),
        ]
        directory = self.root / "directory.part"
        directory.mkdir()
        nested = temporary("directory.part/nested.part", 5000)
        pack = DnaPack(self.root, timeout=2100)
        self.assertTrue(all(not path.exists() for path in stale_startup))
        stale_commit = [
            temporary("crash.part", 4400),
            temporary("state.crash.tmp", 4400),
        ]
        self.updates(pack, "new")
        self.assertTrue(await pack.ensure(force=True))
        self.assertTrue(all(not path.exists() for path in stale_commit))
        self.assertTrue(all(path.is_file() for path in [*kept, nested]))
        self.assertTrue(directory.is_dir())

    def test_pack_lock_wait_has_a_deadline(self):
        pack = DnaPack(self.root)
        with pack._state_lock(threading.Event()) as held:
            self.assertTrue(held)
            with patch("dna.pack.STATE_LOCK_TIMEOUT", 0.05):
                with self.assertRaisesRegex(DnaError, "等待数据包缓存锁超时"):
                    with pack._state_lock(threading.Event()):
                        self.fail("contending lock should time out")

    def test_module_cap_and_memory_error_use_bounded_dna_error(self):
        for config, limit in ((1, 64), (40, 80), (128, 128), (256, 128)):
            pack = DnaPack(self.root, max_mb=config)
            self.assertEqual(
                pack._member_limit("modules/char.data.msgpack"), limit << 20
            )
            self.assertEqual(pack._member_limit("manifest.json"), 8 << 20)
            self.assertGreaterEqual(pack._zip_total_limit, 512 << 20)
        with patch("dna.pack.msgpack.unpackb", side_effect=MemoryError):
            with self.assertRaisesRegex(
                DnaError, "char.data 解码失败：MemoryError"
            ) as raised:
                pack._decode("char.data", bytearray())
        self.assertIsInstance(raised.exception.__cause__, MemoryError)

    async def test_cancel_during_state_preparation_does_not_publish(self):
        seed(self.root, "old")
        original_state = self.state.read_bytes()
        pack = DnaPack(self.root)
        original_checked_at = pack.checked_at
        self.updates(pack, "new")
        prepared = asyncio.Event()
        release = threading.Event()
        cancellation_flags = []
        loop = asyncio.get_running_loop()
        save = pack._save_state
        write = Path.write_text

        def save_state(state, cancelled):
            cancellation_flags.append(cancelled)
            return save(state, cancelled)

        def pause_state_write(path, *args, **kwargs):
            result = write(path, *args, **kwargs)
            if path.name.startswith("state.") and path.suffix == ".tmp":
                loop.call_soon_threadsafe(prepared.set)
                if not release.wait(5):
                    raise RuntimeError("测试等待取消超时")
            return result

        with (
            patch.object(pack, "_save_state", side_effect=save_state),
            patch.object(Path, "write_text", pause_state_write),
        ):
            update = asyncio.create_task(pack.ensure(force=True))
            try:
                await asyncio.wait_for(prepared.wait(), 3)
                update.cancel()
                self.assertTrue(await asyncio.to_thread(cancellation_flags[0].wait, 2))
            finally:
                release.set()
                if not update.done():
                    update.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(update, 3)
        self.assertEqual(pack.checked_at, original_checked_at)
        self.assertEqual(self.state.read_bytes(), original_state)
        self.assertEqual(pack.version, "old")
        self.assertFalse((self.root / "new.zip").exists())
        self.assertFalse(
            list(self.root.glob("*.part")) + list(self.root.glob("state.*.tmp"))
        )

    async def test_each_cold_async_query_uses_a_worker_and_heavy_metadata_is_lazy(self):
        body = package(
            "old",
            module_payloads={
                "char.data": {"default": [{"id": 1, "name": "old"}]},
                "translations.data": {
                    "default": {"example": "value"},
                    "terms": {"two": "词"},
                },
            },
        )
        seed(self.root, "old", body=body)
        loop_thread = threading.get_ident()
        methods = {
            "modules": (),
            "datasets": (),
            "resolve_dataset": ("char",),
            "search": ("char",),
            "record": ("char", "1"),
            "field_names": ("char",),
            "field_values": ("char", "name"),
        }

        for method, args in methods.items():
            with self.subTest(method=method):
                pack = DnaPack(self.root)
                called = []
                inspect = pack._available_data
                decode = pack._decode

                def available(version):
                    called.append(threading.get_ident())
                    return inspect(version)

                with (
                    patch.object(pack, "_available_data", side_effect=available),
                    patch.object(pack, "_decode", wraps=decode) as decoding,
                ):
                    await getattr(pack, method)(*args)
                self.assertTrue(called)
                self.assertTrue(all(thread != loop_thread for thread in called))
                self.assertFalse(
                    any(
                        call.args[0] == "translations.data"
                        for call in decoding.call_args_list
                    )
                )

        pack = DnaPack(self.root)
        with patch.object(pack, "_decode", wraps=pack._decode) as decoding:
            rows = {row["id"]: row for row in pack.datasets_sync()}
            self.assertEqual(rows["translations"]["kind"], "object")
            self.assertIsNone(rows["translations"]["count"])
            self.assertIn("translations:terms", rows)
            for _ in range(2):
                self.assertEqual(
                    await pack.record("translations", "example"),
                    {
                        "key": "example",
                        "data": {"value": "value"},
                    },
                )
            self.assertEqual(
                sum(c.args[0] == "translations.data" for c in decoding.call_args_list),
                2,
            )
        self.assertNotIn("translations.data", pack._data.modules)
        self.assertNotIn("translations", pack._data.datasets)

    async def test_cold_pack_queries_share_warmup_failure_and_backoff(self):
        for interval in (0, 0.01, 12):
            with self.subTest(interval=interval):
                root = self.root / str(interval)
                pack = DnaPack(root, refresh_hours=interval)
                api = DnaClient()
                api.modules = AsyncMock(return_value=[])
                gateway = DnaGateway(api, pack, mode="pack")
                entered = asyncio.Event()
                finish = asyncio.Event()
                requests = 0

                async def respond(_request):
                    nonlocal requests
                    requests += 1
                    entered.set()
                    await finish.wait()
                    return httpx.Response(503)

                self.transport(pack, respond)
                gateway.start_warmup()
                group = [asyncio.create_task(gateway.modules()) for _ in range(5)]
                await asyncio.wait_for(entered.wait(), 3)
                group[0].cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await group[0]
                self.assertFalse(gateway._warm_task.cancelled())
                finish.set()
                errors = await asyncio.gather(*group[1:], return_exceptions=True)
                self.assertTrue(
                    all(
                        isinstance(exc, DnaError) and "503" in str(exc)
                        for exc in errors
                    )
                )
                with self.assertRaises(DnaError):
                    await gateway.modules()
                self.assertEqual(requests, 1)
                api.modules.assert_not_called()
                delay = min(interval * 3600 or 300, 300)
                pack.checked_at = time.time() - (delay - 1)
                self.assertFalse(pack.needs_update())
                pack.checked_at = time.time() - (delay + 1)
                self.assertTrue(pack.needs_update())
                pack.checked_at = time.time()
                gateway.start_warmup(force=True)
                await gateway._warm_task
                self.assertEqual(requests, 2)
                await gateway.aclose()

    async def test_auto_does_not_retry_on_each_cold_query_after_failure(self):
        pack = DnaPack(self.root, refresh_hours=0)
        failing = Mock(return_value=httpx.Response(503))
        self.transport(pack, failing)
        api = DnaClient()
        api.modules = AsyncMock(return_value=[{"id": "remote"}])
        gateway = DnaGateway(api, pack, mode="auto")
        self.addAsyncCleanup(gateway.aclose)
        self.assertEqual(await gateway.modules(), [{"id": "remote"}])
        await gateway._warm_task
        self.assertEqual(await gateway.modules(), [{"id": "remote"}])
        self.assertEqual(failing.call_count, 1)

    async def test_pack_mode_never_reaches_online_api_when_local_archive_disappears(
        self,
    ):
        api = DnaClient()
        api.modules = AsyncMock(return_value=[])
        pack = DnaPack(self.root)
        gateway = DnaGateway(api, pack, mode="pack")
        with (
            patch.object(pack, "is_ready", side_effect=[True, False]),
            patch.object(
                pack,
                "modules",
                side_effect=DnaError("local disappeared"),
            ),
            patch.object(gateway, "start_warmup"),
        ):
            with self.assertRaisesRegex(DnaError, "local disappeared"):
                await gateway.modules()
        api.modules.assert_not_called()

    async def test_concurrent_installs_keep_newer_commit_and_use_distinct_parts(self):
        await self.check_concurrent_install_order(first=1)

    async def test_concurrent_newer_candidate_replaces_middle_committed_first(self):
        await self.check_concurrent_install_order(first=0)

    async def check_concurrent_install_order(self, first):
        seed(self.root, "old")
        packs = DnaPack(self.root), DnaPack(self.root)
        entered = [asyncio.Event(), asyncio.Event()]
        release = [asyncio.Event(), asyncio.Event()]

        class Download(httpx.AsyncByteStream):
            def __init__(self, index, version):
                self.index = index
                self.version = version

            async def __aiter__(self):
                yield package(self.version)
                entered[self.index].set()
                await release[self.index].wait()

        def connect(index, version):
            def respond(request):
                if request.url.path.endswith("versions.json"):
                    order = (
                        ["new", "middle", "old"]
                        if version == "new"
                        else ["middle", "old"]
                    )
                    return httpx.Response(
                        200, json=[{"version": name} for name in order]
                    )
                return httpx.Response(200, stream=Download(index, version))

            self.transport(packs[index], respond)

        connect(0, "middle")
        connect(1, "new")
        tasks = [asyncio.create_task(pack.ensure(force=True)) for pack in packs]
        try:
            await asyncio.wait_for(
                asyncio.gather(*(event.wait() for event in entered)), 3
            )
            paths = list(self.root.glob("*.part"))
            self.assertEqual(len(paths), 2)
            for path in paths:
                self.assertIn(f".{os.getpid()}.", path.name)
            same_name = [pack._temporary_file("new", ".part") for pack in packs]
            try:
                self.assertNotEqual(*same_name)
            finally:
                for path in same_name:
                    path.unlink()
            self.assertEqual(
                (await packs[0].record("char", "1"))["data"]["name"], "old"
            )
            release[first].set()
            await asyncio.wait_for(tasks[first], 3)
            settled_state = self.state.read_bytes()
            self.assertEqual(
                json.loads(settled_state)["version"], "new" if first == 1 else "middle"
            )
            release[1 - first].set()
            await asyncio.wait_for(tasks[1 - first], 3)
            if first == 1:
                self.assertEqual(self.state.read_bytes(), settled_state)
            else:
                self.assertEqual(
                    json.loads(self.state.read_bytes())["previousVersion"], "middle"
                )
            for pack in packs:
                self.assertEqual(
                    (await pack.record("char", "1"))["data"]["name"], "new"
                )
            self.assertEqual([pack.version for pack in packs], ["new", "new"])
            previous = "old.zip" if first == 1 else "middle.zip"
            self.assertEqual(
                {path.name for path in self.root.glob("*.zip")}, {previous, "new.zip"}
            )
            self.assertFalse(list(self.root.glob("*.part")))
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_cancelling_wait_for_another_process_lock_does_not_write_state(self):
        seed(self.root, "old")
        original_state = self.state.read_bytes()
        code = (
            "import sys; from threading import Event; from dna.pack import DnaPack\n"
            "with DnaPack(sys.argv[1])._state_lock(Event()) as locked:\n"
            " print('locked' if locked else 'failed', flush=True); sys.stdin.buffer.read(1)\n"
        )
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-c",
            code,
            str(self.root),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            ready = await asyncio.wait_for(process.stdout.readline(), 5)
            self.assertEqual(ready.strip(), b"locked")
            pack = DnaPack(self.root)
            self.updates(pack, "new")
            entered = asyncio.Event()
            loop = asyncio.get_running_loop()
            commit = pack._commit

            def commit_when_locked(*args, **kwargs):
                loop.call_soon_threadsafe(entered.set)
                return commit(*args, **kwargs)

            with patch.object(pack, "_commit", side_effect=commit_when_locked):
                task = asyncio.create_task(pack.ensure(force=True))
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    self.assertFalse(task.done())
                    self.assertFalse((self.root / "new.zip").exists())
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 3)
            self.assertEqual(self.state.read_bytes(), original_state)
            self.assertFalse(list(self.root.glob("*.part")))
            self.assertEqual(pack.update_stage, "")
        finally:
            process.stdin.close()
            await asyncio.wait_for(process.wait(), 5)

    async def test_msgpack_errors_allow_auto_fallback_after_delayed_decode(self):
        pack = DnaPack(self.root, refresh_hours=0)
        self.updates(
            pack,
            "new",
            package(
                "new",
                module_payloads={
                    "char.data": {"default": [{"id": 1}]},
                    "translations.data": b"\xc1",
                },
            ),
        )
        await pack.ensure()
        api = DnaClient()
        api.record = AsyncMock(return_value={"key": "x", "data": {"value": "remote"}})
        gateway = DnaGateway(api, pack)
        self.addAsyncCleanup(gateway.aclose)
        self.assertEqual(
            (await gateway.record("translations", "x"))["data"]["value"], "remote"
        )
        gateway.mode = "pack"
        with self.assertRaisesRegex(DnaError, "translations.data 解码失败"):
            await gateway.record("translations", "x")
        self.assertEqual((await gateway.record("char", "1"))["data"]["id"], 1)

    async def test_record_projection_and_exact_value_export_deduplication(self):
        seed(
            self.root,
            "old",
            body=package(
                "old",
                module_payloads={
                    "char.data": {
                        "default": [
                            {"id": 1, "name": "same"},
                            {"id": 2, "name": "old"},
                        ],
                        "variant": [
                            {"id": 1, "name": "same"},
                            {"id": 2, "name": "new"},
                        ],
                        "same": [{"id": 1, "name": "same"}, {"id": 2, "name": "old"}],
                    },
                    "storysummary.data": {
                        "default": {"chain": "text"},
                        "variant": {"chain": "different"},
                    },
                    "book.data": {"default": [{"title": "no id", "keep": True}]},
                },
            ),
        )
        pack = DnaPack(self.root)
        names = {row["id"] for row in await pack.datasets()}
        self.assertTrue({"char:variant", "storysummary:variant"} <= names)
        self.assertNotIn("char:same", names)
        self.assertEqual(
            await pack.record("storysummary", "chain", ["value"]),
            {
                "key": "chain",
                "data": {"value": "text"},
            },
        )
        self.assertEqual(
            await pack.record("book", "0", ["title"]),
            {
                "key": "0",
                "data": {"title": "no id"},
            },
        )


class ClientAuditTests(unittest.IsolatedAsyncioTestCase):
    def test_public_error_keeps_normal_slashes_and_redacts_real_paths(self):
        for message in (
            "版本 1.2.5 / 1.2.4 不一致",
            "配置项 data_source / pack 模式",
            "找不到数据集「/npc」，可用模块例如：char",
        ):
            self.assertEqual(public_error(message), message)
        for path in (
            r"C:\Hidden\private.log",
            r"\\local\share\private.log",
            "/opt/hidden/a.json",
            "/etc/passwd",
            r"'D:\Folder With Spaces\private.json'",
            '"/Users/With Spaces/private.json"',
        ):
            self.assertEqual(
                public_error(f"读取失败（{path}）：请重试"),
                "读取失败（（本机路径已隐藏））：请重试",
            )
        self.assertEqual(
            public_error(
                "失败 url=https://user:pass@example.net/x?token=hidden#private"
            ),
            "失败 url=https://example.net/x",
        )
        path = "/single folder"
        self.assertEqual(
            public_error(f"缓存路径 {path}；请重试", path),
            "缓存路径 （本机路径已隐藏）；请重试",
        )

    def connect(self, handler):
        client = DnaClient()
        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.aclose)
        return client

    async def test_graphql_response_stops_at_the_stream_limit(self):
        block = b"x" * (8 << 20)
        body = Stream(block, block, b"x", b"unread")
        handler = Mock(return_value=httpx.Response(200, stream=body))
        client = self.connect(handler)
        with self.assertRaisesRegex(DnaError, "资料库响应超过上限"):
            await client.gql("query { data }")
        self.assertEqual(body.read, 3)
        self.assertTrue(body.closed)
        self.assertEqual(handler.call_args.args[0].method, "POST")

    async def test_graphql_malformed_shapes_do_not_poison_lookup_caches(self):
        for payload in (
            [],
            {"data": []},
            {"data": 0},
            {"errors": "bad"},
            {"errors": [None]},
        ):
            with self.subTest(payload=payload):
                client = self.connect(lambda _: httpx.Response(200, json=payload))
                with self.assertRaises(DnaError):
                    await client.gql("query { data }")

        good_rows = [{"id": "char", "label": "角色"}]
        for field, method, params, bad in (
            ("gameDataModules", "modules", (), [{"id": []}]),
            ("gameDataSets", "datasets", (None,), {"id": "char"}),
            ("gameDataSets", "datasets", ("char",), [False]),
            ("gameData", "search", ("char",), {"items": {"key": "1"}}),
            ("gameData", "search", ("char",), {"items": [{"data": {}}]}),
            ("gameDataRecord", "record", ("char", "1"), []),
            ("gameDataFields", "field_names", ("char",), [None]),
            ("gameDataFieldValues", "field_values", ("char", "name"), ["wrong"]),
        ):
            with self.subTest(field=field, bad=bad):
                valid = {
                    "gameDataModules": good_rows,
                    "gameDataSets": good_rows,
                    "gameData": {"items": [{"key": "1", "data": {}}]},
                    "gameDataRecord": {"key": "1", "data": {}},
                    "gameDataFields": ["name"],
                    "gameDataFieldValues": [{"value": "text", "count": 1}],
                }[field]
                handler = Mock(
                    side_effect=[
                        httpx.Response(200, json={"data": {field: bad}}),
                        httpx.Response(200, json={"data": {field: valid}}),
                    ]
                )
                client = self.connect(handler)
                with self.assertRaises(DnaError):
                    await getattr(client, method)(*params)
                self.assertEqual(await getattr(client, method)(*params), valid)
                self.assertEqual(handler.call_count, 2)

        client = self.connect(lambda _: httpx.Response(200, json={"data": None}))
        self.assertEqual(await client.gql("query {}"), {})

    async def test_record_query_uses_original_key_before_projection(self):
        def respond(request):
            payload = json.loads(request.content)
            self.assertEqual(
                payload,
                {
                    "query": Q_RECORD,
                    "variables": {"dataset": "storysummary", "key": "chain-id"},
                },
            )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "gameDataRecord": {
                            "key": "chain-id",
                            "data": {"value": "story text", "unused": True},
                        }
                    }
                },
            )

        client = self.connect(respond)
        self.assertEqual(
            await client.record("storysummary", "chain-id", ["value"]),
            {
                "key": "chain-id",
                "data": {"value": "story text"},
            },
        )


class QueryAuditTests(unittest.IsolatedAsyncioTestCase):
    def test_sort_places_missing_last_in_both_directions_and_preserves_ties(self):
        local = LocalDataset(
            "audit",
            "audit",
            normalize(
                [
                    {"id": "a", "tie": 1},
                    {"id": "b", "score": 20},
                    {"id": "c", "score": 2},
                    {"id": "d", "tie": 2, "score": None},
                ]
            ),
        )
        for order, expected in (
            ("ASC", ["c", "b", "d", "a"]),
            ("DESC", ["b", "c", "d", "a"]),
        ):
            with self.subTest(order=order):
                result = local.search(
                    sort=[
                        {"field": "score", "order": order},
                        {"field": "tie", "order": "DESC"},
                    ]
                )
                self.assertEqual([row["key"] for row in result["items"]], expected)

    async def test_story_finds_evidence_beyond_8000_and_marks_nontext_hits(self):
        data = {"content": ["unrelated " * 1000, {"nested": "前文 ActualNEEDLE 后文"}]}
        client = types.SimpleNamespace(
            search=AsyncMock(
                return_value={
                    "total": 1,
                    "items": [{"key": "id", "data": data}],
                }
            )
        )
        result = await story.search_story(
            client, "actualneedle", scope="dialog", width=12
        )
        self.assertIn("前文 ActualNEEDLE 后文", result)
        self.assertNotIn("unrelated", result)
        self.assertIn(
            "文本未直接命中", render.extract_snippet({"1234": "context"}, "1234")
        )

    async def test_story_summary_error_is_visible_and_bad_dialogue_shapes_are_skipped(
        self,
    ):
        data = {
            "quests": [
                None,
                "invalid",
                {"nodes": {}},
                {
                    "name": "valid",
                    "nodes": [
                        1,
                        {"dialogues": None},
                        {"dialogues": {}},
                        {
                            "dialogues": [
                                None,
                                {},
                                {"content": {"oops": 1}},
                                {"content": "正文", "npc": 5},
                            ]
                        },
                    ],
                },
            ]
        }
        self.assertEqual(story._collect_dialogues(None, 10), [])
        self.assertEqual(story._collect_dialogues({"quests": 3}, 10), [])
        self.assertEqual(
            story._collect_dialogues(data, 10),
            [{"quest": "valid", "npc": 5, "text": "正文"}],
        )
        client = types.SimpleNamespace(
            record=AsyncMock(
                side_effect=[
                    {"key": "one", "data": {"name": "测试任务"}},
                    DnaError("概要不可用"),
                    {"key": "one", "data": data},
                ]
            ),
            npc_names=AsyncMock(return_value={5: "角色"}),
        )
        text = await story.read_story(client, "one", include_dialogue=True)
        self.assertIn("【剧情概要】查询失败：概要不可用", text)
        self.assertIn("角色：正文", text)

    def test_clip_boundary_and_gateway_configuration(self):
        for limit in (0, 1, 5, 20, 30, 500):
            with self.subTest(limit=limit):
                text = clip("字" * 600, limit)
                self.assertEqual(len(text), limit if limit else 600)
                if limit >= 30:
                    self.assertTrue(text.endswith("字）"))
        self.assertEqual(DnaGateway(DnaClient(), max_chars=-10).max_chars, 500)
        self.assertEqual(DnaGateway(DnaClient(), max_chars="bad").max_chars, 2600)
        with self.assertRaisesRegex(ValueError, "data_source"):
            DnaGateway(DnaClient(), mode="invalid")

    def test_selftest_checks_real_hits_and_tracks_skips_separately(self):
        import selftest

        self.assertFalse(selftest.has_alias({"total": 0, "items": []}, "蝴蝶"))
        self.assertFalse(
            selftest.has_alias(
                {
                    "total": 1,
                    "items": [{"data": {"名称": "蝴蝶", "别名": []}}],
                },
                "蝴蝶",
            )
        )
        self.assertTrue(
            selftest.has_alias(
                {
                    "total": 1,
                    "items": [{"data": {"别名": ["蝴蝶"]}}],
                },
                "蝴蝶",
            )
        )
        self.assertFalse(
            selftest.has_story_hits("【剧情概要】查询失败：出错", "剧情概要")
        )
        self.assertTrue(selftest.has_story_hits("【剧情概要】命中 1 条", "剧情概要"))
        chinese = {key: {"locale": "zh"} for key in selftest.CORE_DATASETS}
        api = {**chinese, "char.en": {"locale": "en"}, "map:cache": {"locale": "zh"}}
        pack = {
            **chinese,
            "char.en": {"locale": "en"},
            "onlinemapcache:cache": {"locale": "zh"},
        }
        self.assertEqual(
            selftest.shared_chinese_datasets(api, pack), selftest.CORE_DATASETS
        )
        del pack["char"]
        self.assertEqual(
            selftest.CORE_DATASETS - selftest.shared_chinese_datasets(api, pack),
            {"char"},
        )
        fields = dict.fromkeys(selftest.CHAR_CORE_FIELDS, "same")
        online = {"key": "1101", "data": {**fields, "技能": ["new"]}}
        local = {"key": "1101", "data": {**fields, "技能": ["old"]}}
        self.assertTrue(selftest.same_char_core(online, local))
        local["data"]["属性"] = "different"
        self.assertFalse(selftest.same_char_core(online, local))
        del local["data"]["属性"]
        self.assertFalse(selftest.same_char_core(online, local))
        with (
            patch.object(selftest, "SKIPPED", []),
            patch.object(selftest, "RESULTS", []),
            patch("builtins.print") as output,
        ):
            selftest.skip("工具层", "未安装 pydantic")
            self.assertEqual(selftest.SKIPPED, ["工具层"])
            self.assertEqual(selftest.RESULTS, [])
            self.assertIn("SKIP", output.call_args.args[0])


class PluginAuditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import import_check

        try:
            import_check.install_astrbot_stubs()
        except ImportError as exc:
            self.skipTest(f"工具层依赖未安装：{exc}")
        self.host = import_check
        package_module = types.ModuleType(import_check.PACKAGE_NAME)
        package_module.__path__ = [str(import_check.PLUGIN_DIR)]
        sys.modules.setdefault(import_check.PACKAGE_NAME, package_module)
        self.module = importlib.import_module(f"{import_check.PACKAGE_NAME}.main")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def plugin(self, **config):
        with patch.object(
            self.module.DnaBuilderPlugin, "_pack_cache_dir", return_value=self.root
        ):
            plugin = self.module.DnaBuilderPlugin(
                self.host.FakeContext(),
                {
                    "enable_llm_tools": False,
                    "pack_refresh_hours": 0,
                    **config,
                },
            )
        self.addAsyncCleanup(plugin.terminate)
        return plugin

    async def test_command_cooldown_and_direct_force_continue_to_work(self):
        plugin = self.plugin()
        clock = types.SimpleNamespace(monotonic=Mock(side_effect=[100, 102, 130]))
        with (
            patch.object(self.module, "time", clock),
            patch.object(plugin.client, "start_warmup") as warmup,
        ):
            first = await plugin._handle("数据包 更新")
            blocked = await plugin._handle("数据包 更新")
            last = await plugin._handle("数据包 更新")
            plugin.client.start_warmup(force=True)
        self.assertIn("数据源模式", first)
        self.assertIn("28 秒后", blocked)
        self.assertNotIn("秒后", last)
        self.assertEqual(
            [call.kwargs for call in warmup.call_args_list], [{"force": True}] * 3
        )

    async def test_pack_status_scrubs_chat_output_and_unknown_errors_are_logged(self):
        plugin = self.plugin(
            api_endpoint="https://person:passwd@example.net:8443/graphql?token=abc#secret"
        )
        plugin.pack.last_error = (
            "ReadError https://staff:priv@proxy.example:81/query?key=ghi#fragment "
            r"'C:\Folder With Spaces\secret.log' path=/opt/hidden/private.json"
        )
        with patch.object(plugin.client, "start_warmup"):
            status = await plugin._handle("数据包")
        self.assertIn("https://example.net:8443/graphql", status)
        self.assertIn("https://proxy.example:81/query", status)
        self.assertIn("ReadError", status)
        for private in (
            "person",
            "passwd",
            "abc",
            "#secret",
            "staff",
            "priv",
            "ghi",
            "fragment",
            "secret.log",
            "/opt/",
            str(self.root),
        ):
            self.assertNotIn(private, status)
        self.assertEqual(plugin.pack.status()["cacheDir"], str(self.root.resolve()))

        event = sys.modules["astrbot.api.event"].AstrMessageEvent("/dna 帮助")
        with (
            patch.object(
                plugin,
                "_handle",
                side_effect=RuntimeError("private host path or token"),
            ),
            patch.object(self.module.logger, "exception", create=True) as logged,
        ):
            responses = [response async for response in plugin._dispatch(event)]
        self.assertEqual(responses, ["处理出错，请稍后重试或查看后台日志。"])
        logged.assert_called_once()

    async def test_chat_character_cap_and_strict_configuration_schema(self):
        with self.assertRaisesRegex(ValueError, "data_source"):
            self.plugin(data_source="typo")
        schema = json.loads(
            (self.host.PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8")
        )
        self.assertEqual(schema["data_source"]["options"], ["auto", "pack", "api"])
        self.assertIn("auto", schema["pack_max_mb"]["hint"])
        self.assertIn("pack", schema["pack_max_mb"]["hint"])
        self.assertEqual(
            self.plugin(data_source="api", max_chars="bad").client.max_chars, 2600
        )
        plugin = self.plugin(data_source="api", max_chars=-500)
        self.assertEqual(plugin.client.max_chars, 500)
        event = sys.modules["astrbot.api.event"].AstrMessageEvent("/dna 帮助")
        with patch.object(plugin, "_handle", return_value="长" * 5000):
            replies = [text async for text in plugin._dispatch(event)]
        self.assertEqual(len(replies[0]), 500)

    async def test_blank_data_source_uses_auto(self):
        for value in (None, "", "  \t "):
            with self.subTest(value=value):
                plugin = self.plugin(data_source=value)
                self.assertEqual(plugin.client.mode, "auto")
                self.assertIsNotNone(plugin.pack)

    def test_astrbot_path_priority_and_legacy_compatibility(self):
        fake_file = self.root / "plugin" / "main.py"
        legacy = fake_file.parent / "cache" / "data-pack"
        official = self.root / "official"
        helpers = {
            "astrbot.api.star": types.SimpleNamespace(
                StarTools=types.SimpleNamespace(
                    get_data_dir=Mock(return_value=official)
                )
            ),
            "astrbot.core.star.star_tools": types.SimpleNamespace(
                StarTools=types.SimpleNamespace(
                    get_data_dir=Mock(return_value=self.root / "secondary")
                )
            ),
            "astrbot.core.utils.astrbot_path": types.SimpleNamespace(
                get_astrbot_data_path=Mock(return_value=self.root / "data"),
                get_astrbot_plugin_data_path=Mock(
                    return_value=self.root / "plugin_data"
                ),
            ),
            "astrbot": types.SimpleNamespace(),
        }

        def lookup(name):
            if name not in helpers:
                raise ImportError(name)
            return helpers[name]

        choose = self.module.DnaBuilderPlugin._pack_cache_dir
        with (
            patch.object(self.module, "__file__", str(fake_file)),
            patch.object(self.module, "import_module", side_effect=lookup),
        ):
            self.assertEqual(choose(), official / "data-pack")
            helpers["astrbot.api.star"].StarTools.get_data_dir.assert_called_once_with(
                self.module.PLUGIN_NAME
            )
            legacy.mkdir(parents=True)
            (legacy / "state.json").write_text("{}", encoding="utf-8")
            self.assertEqual(choose(), legacy)
            (official / "data-pack").mkdir(parents=True)
            (official / "data-pack" / "state.json").write_text("{}", encoding="utf-8")
            self.assertEqual(choose(), official / "data-pack")
            (legacy / "state.json").unlink()
            del helpers["astrbot.api.star"]
            self.assertEqual(choose(), self.root / "secondary" / "data-pack")
            del helpers["astrbot.core.star.star_tools"]
            parts = self.module.PLUGIN_NAME, "data-pack"
            self.assertEqual(
                choose(), self.root.joinpath("data", "plugin_data", *parts)
            )
            del helpers["astrbot.core.utils.astrbot_path"].get_astrbot_data_path
            self.assertEqual(choose(), self.root.joinpath("plugin_data", *parts))
            del helpers["astrbot.core.utils.astrbot_path"]
            self.assertEqual(choose(), legacy)

    async def test_compat_tool_registration_dedup_and_identity_cleanup(self):
        existing = types.SimpleNamespace(name="dna_list_data_modules")
        other = types.SimpleNamespace(name="other_tool")
        tools = [existing, other]
        context = types.SimpleNamespace(
            provider_manager=types.SimpleNamespace(
                llm_tools=types.SimpleNamespace(func_list=tools)
            )
        )
        plugin = self.module.DnaBuilderPlugin(context, {"data_source": "api"})
        self.assertEqual(len(tools), 7)
        self.assertEqual(len(plugin._fallback_tools), 5)
        plugin._register_llm_tools()
        self.assertEqual(len(tools), 7)
        same_name_replacement = types.SimpleNamespace(
            name=plugin._fallback_tools[0].name
        )
        tools.append(same_name_replacement)
        await plugin.terminate()
        self.assertEqual(tools, [existing, other, same_name_replacement])

    async def test_all_tool_error_and_early_return_paths_are_clipped(self):
        tools_module = importlib.import_module(f"{self.host.PACKAGE_NAME}.dna.tools")
        error = self.module.DnaError("错" * 4000)
        failing = AsyncMock(side_effect=error)
        client = types.SimpleNamespace(
            max_chars=11,
            modules=failing,
            datasets=failing,
            resolve_dataset=failing,
            search=failing,
            record=failing,
            field_values=failing,
        )
        params = [
            {},
            {"dataset": "char"},
            {"dataset": "char", "key": "k"},
            {"dataset": "char", "field": "f"},
            {"query": "yes"},
            {"chain_id": "id"},
        ]
        for tool, arguments in zip(tools_module.build_tools(client), params):
            with self.subTest(tool=tool.name):
                self.assertEqual(
                    len(await tool.call(None, **arguments)), client.max_chars
                )

        client.resolve_dataset = AsyncMock(return_value=("char", "char"))
        client.field_values = AsyncMock(return_value=[])
        client.field_names = AsyncMock(return_value=["字段" * 100] * 10)
        _, _, get_entry, list_fields, _, _ = tools_module.build_tools(client)
        self.assertLessEqual(len(await get_entry.call(None, dataset="char")), 11)
        self.assertLessEqual(len(await list_fields.call(None, dataset="char")), 11)
        self.assertEqual(
            len(await list_fields.call(None, dataset="char", field="wrong")), 11
        )
        client.field_names.assert_awaited_once()

    async def test_import_check_marks_unavailable_jsonschema_as_skip(self):
        code = (
            "import asyncio, sys; sys.path.insert(0, 'tests'); sys.modules['jsonschema'] = None; "
            "import import_check; raise SystemExit(asyncio.run(import_check.main()))"
        )
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-c",
            code,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        raw, error = await asyncio.wait_for(process.communicate(), 8)
        self.assertEqual(process.returncode, 0, error.decode("utf-8", errors="replace"))
        output = raw.decode("utf-8")
        self.assertIn("SKIP  工具 parameters", output)
        self.assertIn("通过 13 项，跳过 1 项", output)


if __name__ == "__main__":
    unittest.main()
