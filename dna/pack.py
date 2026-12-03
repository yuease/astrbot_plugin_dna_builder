"""官方数据包的下载、验证、缓存与本地查询。"""

from __future__ import annotations

import asyncio
import errno
import io
import json
import math
import ntpath
import os
import re
import stat
import struct
import tempfile
import time
import zipfile
import zlib
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PureWindowsPath
from threading import Event, RLock
from typing import Any
from urllib.parse import quote

import httpx
import msgpack

from .client import DnaError, bounded_chunks, normalize_max_chars, read_bounded
from .labels import HEAVY_MODULES, module_label
from .store import LocalDataset, normalize

DEFAULT_PACK_BASE_URL = "https://cdn.dobapp.cc/data-pack/"
USER_AGENT = "astrbot-plugin-dna-builder/1.2.7 (+https://github.com/yuease/astrbot_plugin_dna_builder)"

MANIFEST_FILE = "manifest.json"
VERSIONS_FILE = "versions.json"
STATE_FILE = "state.json"
STATE_LOCK_TIMEOUT = 30.0
STATE_IO_ATTEMPTS = 5
STATE_IO_RETRY_DELAY = 0.02
MODULE_CACHE_SIZE = 4
DATASET_CACHE_SIZE = 12
ZIP_MEMBER_LIMIT = 4096
MANIFEST_LIMIT = 8 << 20
VERSIONS_LIMIT = 2 << 20
_LOCALE_SUFFIXES = ("en", "fr", "jp", "kr", "tc")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_IDENTITY = {"Accept-Encoding": "identity"}
_ZIP_ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    EOFError,
    zipfile.BadZipFile,
    zlib.error,
)
_ZIP_DIRECTORY_HEADER = struct.Struct("<4s24xHHH12x")
_ZIP_DIRECTORY_SIGNATURE = b"PK\x01\x02"

IndexEntry = tuple[str, str, str, int | None]
FileStamp = tuple[int, int, int, int]
_windows_reserved = getattr(
    ntpath, "isreserved", lambda name: PureWindowsPath(name).is_reserved()
)


class _ZipFileReader(io.BufferedReader):
    """在 ZipFile 一次读入中央目录前，按实际目录条目计数。"""

    checking_directory = True

    def read(self, size: int = -1) -> bytes:
        if self.checking_directory and size >= _ZIP_DIRECTORY_HEADER.size:
            start = self.tell()
            signature = super().read(4)
            self.seek(start)
            if signature == _ZIP_DIRECTORY_SIGNATURE:
                try:
                    self._check_directory(size)
                finally:
                    self.seek(start)
        return super().read(size)

    def _check_directory(self, size: int) -> None:
        count = 0
        while size:
            if count >= ZIP_MEMBER_LIMIT:
                raise DnaError("数据包 ZIP 成员数超过上限")
            header = super().read(_ZIP_DIRECTORY_HEADER.size)
            if len(header) < _ZIP_DIRECTORY_HEADER.size:
                raise DnaError("数据包 ZIP 中央目录不完整")
            signature, name_size, extra_size, comment_size = (
                _ZIP_DIRECTORY_HEADER.unpack(header)
            )
            extra = name_size + extra_size + comment_size
            size -= _ZIP_DIRECTORY_HEADER.size + extra
            if signature != _ZIP_DIRECTORY_SIGNATURE or size < 0:
                raise DnaError("数据包 ZIP 中央目录结构不合法")
            self.seek(extra, os.SEEK_CUR)
            count += 1


@dataclass
class _PackData:
    """一个已选定的版本及其查询缓存，ZIP 句柄仅在读取期间打开。"""

    version: str
    path: Path
    manifest: dict
    stamp: FileStamp
    verified: bool = False
    index: dict[str, IndexEntry] | None = None
    duplicates: set[str] = field(default_factory=set)
    modules: OrderedDict[str, dict] = field(default_factory=OrderedDict)
    datasets: OrderedDict[str, LocalDataset] = field(default_factory=OrderedDict)


def error_detail(exc: Exception) -> str:
    """保留异常类型，避免空消息丢失原因。"""
    message = str(exc).strip()
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def _version_id(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not _VERSION.fullmatch(value)
        or ".." in value
        or _windows_reserved(f"{value}.zip")
    ):
        raise DnaError("数据包版本号不合法")
    return value


def _checked_at(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return result if math.isfinite(result) and 0 <= result <= time.time() + 60 else 0.0


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _build_time(value: Any) -> float | None:
    if isinstance(value, str):
        try:
            date = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if date.tzinfo is not None:
                return date.timestamp()
        except (ValueError, OSError, OverflowError):
            pass
    return None


async def _settle_worker(task: asyncio.Task) -> None:
    """等待后台线程关闭文件，即使调用方再次取消也不遗留句柄。"""
    while True:
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                return
        except Exception:
            return
        else:
            return


class _StateLockTimeout(DnaError):
    """另一个进程仍持有缓存锁。"""


class DnaPack:
    """官方数据包后端，提供和在线查询一致的接口。"""

    def __init__(
        self,
        cache_dir: str | Path,
        base_url: str = DEFAULT_PACK_BASE_URL,
        timeout: float = 60.0,
        refresh_hours: float = 12.0,
        max_mb: int = 128,
        max_chars: int = 2600,
        proxy: str = "",
    ) -> None:
        self.base = (base_url or DEFAULT_PACK_BASE_URL).rstrip("/") + "/"
        self.cache_dir = Path(cache_dir).resolve()
        self.timeout = max(5.0, float(timeout or 60.0))
        self.refresh_hours = max(
            0.0, float(12.0 if refresh_hours is None else refresh_hours)
        )
        self.max_bytes = max(1, int(max_mb or 128)) * 1048576
        self.max_chars = normalize_max_chars(max_chars)
        self.proxy = (proxy or "").strip()

        self.version = ""
        self.previous_version = ""
        self.built_at = ""
        self.package_file = ""
        self.checked_at = 0.0
        self.last_error = ""
        self.update_stage = ""

        self._http: httpx.AsyncClient | None = None
        self._data: _PackData | None = None
        self._bad_archive: tuple[str, FileStamp] | None = None
        self._state_stamp: FileStamp | None = None
        self._lock = asyncio.Lock()
        self._cache_lock = RLock()
        self._load_state()

    # ------------------------------------------------------------ 缓存与状态

    def _safe_path(self, path: Path) -> Path:
        """缓存操作只能接触缓存根目录内的文件。"""
        try:
            resolved = path.resolve()
            root = self.cache_dir.resolve()
            symlink = path.is_symlink()
        except (OSError, RuntimeError) as exc:
            raise DnaError("无法解析数据包缓存路径") from exc
        if root != self.cache_dir or root not in resolved.parents or symlink:
            raise DnaError("数据包缓存路径越界")
        return resolved

    def _stamp(self, path: Path) -> FileStamp | None:
        try:
            info = self._safe_path(path).stat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise DnaError("数据包缓存目标不是普通文件")
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)

    def _version_path(self, version: str) -> Path:
        return self._safe_path(self.cache_dir / f"{_version_id(version)}.zip")

    @property
    def zip_path(self) -> Path:
        return self._version_path(self.version or "pack")

    def _read_state(self) -> dict:
        path = self.cache_dir / STATE_FILE
        for attempt in range(STATE_IO_ATTEMPTS):
            try:
                state = json.loads(self._safe_path(path).read_text(encoding="utf-8"))
            except PermissionError:
                if attempt + 1 == STATE_IO_ATTEMPTS:
                    raise
                time.sleep(STATE_IO_RETRY_DELAY)
            except (OSError, ValueError, RecursionError):
                return {}
            else:
                return state if isinstance(state, dict) else {}
        return {}

    def _state_version(self, state: dict, key: str) -> str:
        try:
            value = _version_id(state.get(key))
            self._version_path(value)
        except DnaError:
            return ""
        return value

    def _load_state(self) -> None:
        """校验状态及 ZIP 结构，活动包损坏时尝试上一个已验证的版本。"""
        self._clean_temporary_files()
        try:
            stamp = self._stamp(self.cache_dir / STATE_FILE)
            state = self._read_state()
        except PermissionError:
            return
        active = self._state_version(state, "version")
        previous = self._state_version(state, "previousVersion")
        data = self._available_data(active)
        if data is None:
            data = self._available_data(previous)
            previous = ""
        self._activate(data, previous, state)
        self._state_stamp = stamp

    def _available_data(self, version: str) -> _PackData | None:
        if not version:
            return None
        try:
            path = self._version_path(version)
            stamp = self._stamp(path)
            if not stamp or self._bad_archive == (version, stamp):
                return None
            data = self._data
            if data is not None and data.version == version and data.stamp == stamp:
                return data
            return self._inspect(path, version)
        except (OSError, DnaError):
            return None

    def _activate(self, data: _PackData | None, previous: str, state: dict) -> None:
        self._data = data
        self.version = data.version if data else ""
        self.previous_version = previous if data and previous != data.version else ""
        self.built_at = _as_text(
            (data.manifest.get("builtAt") if data else "")
            or (
                state.get("builtAt")
                if self.version and self.version == state.get("version")
                else ""
            )
        )
        self.package_file = (
            _as_text(state.get("packageFile"))
            if self.version == state.get("version")
            else ""
        )
        self.checked_at = _checked_at(state.get("checkedAt"))
        self.last_error = _as_text(state.get("lastError"))

    def _temporary_file(self, prefix: str, suffix: str) -> Path:
        prefix = f"{prefix}.{os.getpid()}."
        self._safe_path(self.cache_dir / f"{prefix}check{suffix}")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=self.cache_dir)
        os.close(fd)
        return self._safe_path(Path(name))

    @contextmanager
    def _state_lock(self, cancelled: Event) -> Iterator[bool]:
        """跨进程串行化缓存事务。仅在线程中等待文件锁。"""
        path = self._safe_path(self.cache_dir / ".state.lock")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        with self._safe_path(path).open("a+b") as lock:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)

                def acquire() -> None:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)

                def release() -> None:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                def acquire() -> None:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

                def release() -> None:
                    fcntl.flock(lock, fcntl.LOCK_UN)

            deadline = time.monotonic() + STATE_LOCK_TIMEOUT
            while not cancelled.is_set():
                if time.monotonic() >= deadline:
                    raise _StateLockTimeout("等待数据包缓存锁超时")
                try:
                    acquire()
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 and not cancelled.is_set():
                        raise _StateLockTimeout("等待数据包缓存锁超时") from exc
                    cancelled.wait(min(0.05, max(0.0, remaining)))
                else:
                    try:
                        yield True
                    finally:
                        release()
                    return
            yield False

    def _save_state(self, state: dict, cancelled: Event) -> bool:
        """持有文件锁时，将完整状态原子替换到磁盘。"""
        for key in ("version", "previousVersion"):
            if state[key]:
                self._version_path(state[key])
        tmp = self._temporary_file("state", ".tmp")
        try:
            self._safe_path(tmp).write_text(
                json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False),
                encoding="utf-8",
            )
            source = self._safe_path(tmp)
            destination = self._safe_path(self.cache_dir / STATE_FILE)
            for attempt in range(STATE_IO_ATTEMPTS):
                if cancelled.is_set():
                    return False
                try:
                    os.replace(source, destination)
                except PermissionError:
                    if attempt + 1 == STATE_IO_ATTEMPTS:
                        raise
                    cancelled.wait(STATE_IO_RETRY_DELAY)
                else:
                    return True
            return False
        finally:
            with suppress(OSError, DnaError):
                self._safe_path(tmp).unlink(missing_ok=True)

    def is_ready(self) -> bool:
        """活动版本是否存在；结构验证由启动恢复或查询线程完成。"""
        version = self.version
        if not version:
            return False
        try:
            stamp = self._stamp(self._version_path(version))
        except OSError:
            return False
        return bool(stamp and stamp[2] and self._bad_archive != (version, stamp))

    def status(self) -> dict:
        """给指令和日志用的状态摘要。"""
        version = self.version
        try:
            size = self._version_path(version).stat().st_size if version else 0
        except OSError:
            size = 0
        return {
            "ready": self.is_ready(),
            "version": version,
            "previousVersion": self.previous_version,
            "builtAt": self.built_at,
            "checkedAt": self.checked_at,
            "cacheDir": str(self.cache_dir),
            "sizeMB": round(size / 1048576, 1),
            "lastError": self.last_error,
            "updateStage": self.update_stage,
        }

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout),
                headers={"User-Agent": USER_AGENT},
                follow_redirects=False,
                proxy=self.proxy or None,
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
        self._http = None

    # -------------------------------------------------------- 版本检查与下载

    def needs_update(self) -> bool:
        ready = self.is_ready()
        interval = self.refresh_hours * 3600
        elapsed = time.time() - self.checked_at
        if elapsed < 0:
            return True
        if self.last_error and (not ready or interval > 0):
            return elapsed >= min(interval or 300, 300)
        return not ready or (interval > 0 and elapsed >= interval)

    async def ensure(self, force: bool = False) -> bool:
        """按需更新。更新失败时继续使用活动包，冷启动失败则报错。"""
        async with self._lock:
            if not force and not self.needs_update():
                if self.is_ready():
                    return True
                raise DnaError(self.last_error or "数据包暂不可用，请稍后重试")

            self.update_stage = "获取版本清单"
            observed = {}
            try:
                observed = await asyncio.to_thread(self._read_state)
                versions = await self._fetch_versions()
                latest = versions[0]
                if latest["version"] != self.version or not self.is_ready():
                    await self._install(latest, observed, versions)
                else:
                    await self._commit_async(observed)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                error = f"{self.update_stage}失败：{error_detail(exc)}"
                if isinstance(exc, _StateLockTimeout):
                    self.checked_at = time.time()
                    self.last_error = error
                else:
                    try:
                        await self._commit_async(observed, error=error)
                    except (OSError, DnaError) as state_error:
                        self.checked_at = time.time()
                        self.last_error = (
                            f"{error}；写入状态失败：{error_detail(state_error)}"
                        )
                if not self.is_ready() or not isinstance(
                    exc, (DnaError, httpx.HTTPError, OSError)
                ):
                    raise DnaError(self.last_error or error) from exc
            finally:
                self.update_stage = ""
            return True

    @staticmethod
    def _package_name(value: Any) -> str:
        if (
            not isinstance(value, str)
            or any(char in value for char in ("\\", ":", "?", "#", "%"))
            or any(not char.isprintable() for char in value)
            or any(segment in ("", ".", "..") for segment in value.split("/"))
        ):
            raise DnaError("数据包 packageFile 必须是安全的相对文件名")
        return value

    async def _fetch_versions(self) -> list[dict]:
        client = await self._client()
        for attempt in range(3):
            try:
                async with client.stream(
                    "GET", f"{self.base}{VERSIONS_FILE}", headers=_IDENTITY
                ) as response:
                    if response.status_code != 200:
                        raise DnaError(
                            f"数据包版本列表返回 HTTP {response.status_code}"
                        )
                    body = await read_bounded(
                        response, VERSIONS_LIMIT, "数据包版本列表"
                    )
                break
            except httpx.HTTPError as exc:
                if attempt == 2:
                    raise DnaError(
                        f"数据包版本列表获取失败：{error_detail(exc)}"
                    ) from exc
                await asyncio.sleep(0.5 * (attempt + 1))

        try:
            versions = json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise DnaError("数据包版本列表不是合法 JSON") from exc
        if not isinstance(versions, list) or not versions:
            raise DnaError("数据包版本列表为空")
        for entry in versions:
            if not isinstance(entry, dict):
                raise DnaError("数据包版本信息不是对象")
            version = _version_id(entry.get("version"))
            self._package_name(entry.get("packageFile", f"{version}.zip"))
        return versions

    async def _install(
        self, latest: dict, observed: dict, versions: list[dict]
    ) -> None:
        version = _version_id(latest.get("version"))
        package_file = self._package_name(latest.get("packageFile", f"{version}.zip"))
        target = self._version_path(version)
        part: Path | None = None
        try:
            candidate = None
            stamp = self._stamp(target)
            if stamp and stamp[2]:
                self.update_stage = f"校验数据包 v{version}"
                with suppress(DnaError):
                    candidate = await self._validate_candidate(target, version)
            if candidate is None:
                self.update_stage = f"下载数据包 v{version}"
                part = self._temporary_file(version, ".part")
                await self._download(
                    f"{self.base}{quote(package_file, safe='/')}", part
                )

                self.update_stage = f"校验数据包 v{version}"
                candidate = await self._validate_candidate(part, version)
            self.update_stage = f"安装数据包 v{version}"
            await self._commit_async(
                observed,
                candidate=candidate,
                part=part,
                latest=latest,
                versions=versions,
            )
        finally:
            if part is not None:
                with suppress(OSError, DnaError):
                    self._safe_path(part).unlink(missing_ok=True)

    async def _validate_candidate(self, path: Path, version: str) -> _PackData:
        validation = asyncio.create_task(
            asyncio.to_thread(self._candidate, path, version)
        )
        try:
            return await asyncio.shield(validation)
        except asyncio.CancelledError:
            # Windows 关闭校验线程的短句柄之后，才能回收下载文件。
            await _settle_worker(validation)
            raise

    async def _commit_async(self, observed: dict, **kwargs: Any) -> None:
        cancelled = Event()
        task = asyncio.create_task(
            asyncio.to_thread(self._commit, observed, cancelled, **kwargs)
        )
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled.set()
            await _settle_worker(task)
            raise

    def _commit(
        self,
        observed: dict,
        cancelled: Event,
        *,
        candidate: _PackData | None = None,
        part: Path | None = None,
        latest: dict | None = None,
        versions: list[dict] | None = None,
        error: str = "",
    ) -> None:
        with self._state_lock(cancelled) as locked:
            if not locked or cancelled.is_set():
                return
            disk = self._read_state()
            disk_version = self._state_version(disk, "version")
            previous = self._state_version(disk, "previousVersion")
            active = self._available_data(disk_version) or self._available_data(
                previous
            )
            if active is None:
                active = self._available_data(self.version)
            peer_committed = (
                active
                and disk_version != self._state_version(observed, "version")
                and active.version == disk_version
            )

            latest = latest or {}
            package_file = (
                disk.get("packageFile")
                if active and active.version == disk_version
                else self.package_file
            )
            built_at = (
                disk.get("builtAt")
                if active and active.version == disk_version
                else self.built_at
            ) or ""
            if (
                candidate is not None
                and active is not None
                and candidate.version != active.version
            ):
                order = {
                    entry["version"]: index
                    for index, entry in enumerate(versions or [])
                }
                active_time = _build_time(active.manifest.get("builtAt") or built_at)
                candidate_time = _build_time(
                    candidate.manifest.get("builtAt") or latest.get("builtAt")
                )
                active_rank = order.get(active.version)
                candidate_rank = order.get(candidate.version)
                older_by_rank = (
                    active_rank is not None
                    and candidate_rank is not None
                    and active_rank < candidate_rank
                )
                newer_by_rank = (
                    active_rank is not None
                    and candidate_rank is not None
                    and candidate_rank < active_rank
                )
                older_by_time = (
                    active_time is not None
                    and candidate_time is not None
                    and candidate_time < active_time
                )
                newer_by_time = (
                    active_time is not None
                    and candidate_time is not None
                    and candidate_time > active_time
                )
                older = (
                    (active.version == disk_version and candidate.version == previous)
                    or older_by_rank
                    or older_by_time
                )
                # 并发清单可能来自旧镜像。有明确顺序或构建时间时才覆盖刚发布的版本。
                if older or (peer_committed and not (newer_by_rank or newer_by_time)):
                    candidate = None

            if candidate is None and peer_committed:
                if not cancelled.is_set():
                    with self._cache_lock:
                        self._activate(active, previous, disk)
                return

            target = self._version_path(candidate.version) if candidate else None
            if candidate is not None and target is not None:
                if (
                    active is not None
                    and candidate.version != active.version
                    and target == active.path
                ):
                    raise DnaError("不同版本解析到了同一个数据包缓存文件")
                stamp = self._stamp(target)
                if part is None and stamp != candidate.stamp:
                    candidate = self._candidate(target, candidate.version)
                elif part is not None and stamp and stamp[2]:
                    # 优先复用另一个进程安装的好包，坏包用已验证的下载替换。
                    try:
                        cached = self._candidate(target, candidate.version)
                    except DnaError:
                        pass
                    else:
                        candidate = cached
                        part = None
            if candidate is not None:
                if active and active.version != candidate.version:
                    previous = active.version
                    if not active.verified:
                        try:
                            self._candidate(active.path, active.version)
                        except DnaError:
                            previous = self._state_version(disk, "previousVersion")
                elif not active:
                    previous = ""
                active = candidate
                package_file = self._package_name(
                    latest.get("packageFile", f"{candidate.version}.zip")
                )
                built_at = _as_text(
                    candidate.manifest.get("builtAt") or latest.get("builtAt")
                )
            if active is None or previous == active.version:
                previous = ""
            state = {
                "version": active.version if active else "",
                "previousVersion": previous,
                "builtAt": built_at if active else "",
                "packageFile": _as_text(package_file) if active else "",
                "checkedAt": time.time(),
                "lastError": error,
            }

            if cancelled.is_set():
                return
            created_target = False
            if candidate is not None and part is not None and target is not None:
                created_target = not target.exists()
                os.replace(self._safe_path(part), self._safe_path(target))
                candidate.path = target
            committed = False
            try:
                committed = self._save_state(state, cancelled)
            finally:
                if not committed and created_target:
                    with suppress(OSError, DnaError):
                        self._safe_path(target).unlink()
            if not committed:
                return

            with self._cache_lock:
                self._activate(active, previous, state)
            if candidate is not None:
                self._clean_history(state)

    def _clean_history(self, state: dict) -> None:
        retained = {state["version"].casefold(), state["previousVersion"].casefold()}
        with suppress(OSError):
            for path in self.cache_dir.glob("*.zip"):
                if path.stem.casefold() not in retained:
                    with suppress(OSError, DnaError):
                        self._safe_path(path).unlink()
        self._clean_temporary_files()

    def _clean_temporary_files(self) -> None:
        cutoff = (time.time() - max(self.timeout * 2, 3600)) * 1_000_000_000
        with suppress(OSError):
            for pattern in ("*.part", "state.*.tmp"):
                for path in self.cache_dir.glob(pattern):
                    with suppress(OSError, DnaError):
                        stamp = self._stamp(path)
                        if stamp is not None and stamp[3] < cutoff:
                            self._safe_path(path).unlink(missing_ok=True)

    async def _download(self, url: str, dest: Path) -> int:
        """整包流式下载，传输中断或空体时重新使用 Range 下载。"""
        initial_error = None
        try:
            written = await self._stream_to_file(url, dest)
        except httpx.HTTPError as exc:
            initial_error = exc
            written = 0
        if not written:
            written = await self._download_ranged(url, dest)
        if not written:
            detail = (
                error_detail(initial_error) if initial_error else "服务器未返回内容"
            )
            raise DnaError(f"数据包下载失败：{detail}") from initial_error
        return written

    async def _stream_to_file(self, url: str, dest: Path) -> int:
        client = await self._client()
        written = 0
        async with client.stream("GET", url, headers=_IDENTITY) as response:
            if response.status_code != 200:
                raise DnaError(f"数据包下载返回 HTTP {response.status_code}")
            with ExitStack() as stack:
                handle = None
                async for chunk in bounded_chunks(
                    response, self.max_bytes, "数据包体积"
                ):
                    if handle is None:
                        handle = stack.enter_context(self._safe_path(dest).open("wb"))
                    handle.write(chunk)
                    written += len(chunk)
        return written

    async def _download_ranged(self, url: str, dest: Path) -> int:
        client = await self._client()
        chunk_size = 256 << 10
        async with client.stream(
            "GET", url, headers={**_IDENTITY, "Range": "bytes=0-0"}
        ) as probe:
            if probe.status_code != 206:
                return 0
            match = re.fullmatch(
                r"bytes 0-0/([0-9]{1,20})", probe.headers.get("content-range", "")
            )
            if not match:
                return 0
            total = int(match[1])
            if total > self.max_bytes:
                raise DnaError(f"数据包体积 {total} 字节超过上限")
            if (
                not total
                or len(await read_bounded(probe, 64 << 10, "数据包分片探测")) != 1
            ):
                raise DnaError("数据包分片探测响应不完整")

        written = 0
        with self._safe_path(dest).open("wb") as handle:
            while written < total:
                end = min(written + chunk_size - 1, total - 1)
                expected_range = f"bytes {written}-{end}/{total}"
                for attempt in range(3):
                    try:
                        async with client.stream(
                            "GET",
                            url,
                            headers={**_IDENTITY, "Range": f"bytes={written}-{end}"},
                        ) as response:
                            response.raise_for_status()
                            if (
                                response.status_code != 206
                                or response.headers.get("content-range")
                                != expected_range
                            ):
                                raise DnaError("数据包分片范围不匹配，请稍后重试")
                            body = await read_bounded(
                                response, end - written + 1, "数据包分片"
                            )
                        break
                    except httpx.HTTPError as exc:
                        if attempt == 2:
                            raise DnaError(
                                f"数据包分片下载失败：{error_detail(exc)}"
                            ) from exc
                        await asyncio.sleep(0.5 * (attempt + 1))
                if len(body) != end - written + 1:
                    raise DnaError("数据包分片不完整，请稍后重试")
                handle.write(body)
                written += len(body)
        return written

    # -------------------------------------------------------------- ZIP 校验

    @property
    def _zip_total_limit(self) -> int:
        return max(self.max_bytes * 8, 512 << 20)

    def _member_limit(self, name: str) -> int:
        return (
            MANIFEST_LIMIT
            if name == MANIFEST_FILE
            else min(max(self.max_bytes * 2, 64 << 20), 128 << 20)
        )

    @contextmanager
    def _open_archive(self, path: Path) -> Iterator[zipfile.ZipFile]:
        with _ZipFileReader(self._safe_path(path).open("rb", buffering=0)) as raw:
            with zipfile.ZipFile(raw) as archive:
                raw.checking_directory = False
                yield archive

    def _member_infos(self, archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
        infos = archive.infolist()
        if len(infos) > ZIP_MEMBER_LIMIT:
            raise DnaError("数据包 ZIP 成员数超过上限")
        members = {}
        total = 0
        for info in infos:
            if info.filename in members:
                raise DnaError("数据包 ZIP 包含同名成员")
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise DnaError("数据包 ZIP 使用不支持的压缩方式")
            if info.file_size > self._member_limit(info.filename):
                raise DnaError(f"数据包 ZIP 成员 {info.filename} 超过大小上限")
            total += info.file_size
            if total > self._zip_total_limit:
                raise DnaError("数据包 ZIP 累计解压大小超过上限")
            members[info.filename] = info
        return members

    @staticmethod
    def _read_member(
        archive: zipfile.ZipFile,
        info: zipfile.ZipInfo,
        limit: int,
        *,
        retain: bool = True,
    ) -> tuple[bytearray, int]:
        data = bytearray()
        size = 0
        with archive.open(info) as reader:
            while chunk := reader.read(min(256 << 10, limit - size + 1)):
                size += len(chunk)
                if size > limit:
                    raise DnaError(f"数据包 ZIP 成员 {info.filename} 超过解压上限")
                if retain:
                    data.extend(chunk)
        return data, size

    @staticmethod
    def _module_file(key: str) -> str:
        return f"modules/{key}.msgpack"

    def _inspect(self, path: Path, version: str) -> _PackData:
        path = self._safe_path(path)
        try:
            stamp = self._stamp(path)
            if not stamp:
                raise DnaError("数据包缓存文件不存在")
            if stamp[2] > self.max_bytes:
                raise DnaError("数据包体积超过上限")
            with self._open_archive(path) as archive:
                members = self._member_infos(archive)
                info = members.get(MANIFEST_FILE)
                if info is None:
                    raise DnaError("数据包缺少 manifest.json")
                raw, _ = self._read_member(archive, info, MANIFEST_LIMIT)
                manifest = json.loads(raw)
                if not isinstance(manifest, dict):
                    raise DnaError("数据包 manifest 必须是对象")
                declared_version = manifest.get("version")
                if (
                    declared_version not in (None, "")
                    and _version_id(declared_version) != version
                ):
                    raise DnaError("数据包 manifest 版本与版本清单不一致")
                modules = manifest.get("modules")
                if not isinstance(modules, dict) or not modules:
                    raise DnaError("数据包 manifest 缺少有效模块表")
                for key, module in modules.items():
                    if (
                        not isinstance(module, dict)
                        or not isinstance(module.get("exports", []), list)
                        or any(
                            not isinstance(export, str) or not export
                            for export in module.get("exports", [])
                        )
                        or not re.fullmatch(r"[A-Za-z0-9._-]+", key)
                        or ".." in key
                    ):
                        raise DnaError("数据包 manifest 模块声明不合法")
                    member = members.get(self._module_file(key))
                    if member is None or member.is_dir():
                        raise DnaError(f"数据包缺少声明的模块 {key}")
        except DnaError:
            raise
        except (*_ZIP_ERRORS, RecursionError) as exc:
            raise DnaError(f"无法读取数据包 manifest：{error_detail(exc)}") from exc
        return _PackData(version, path, manifest, stamp)

    @staticmethod
    def _decode(module_key: str, raw: bytearray) -> dict:
        try:
            value = msgpack.unpackb(raw, raw=False, strict_map_key=False)
        except (
            msgpack.UnpackException,
            ValueError,
            TypeError,
            OverflowError,
            RecursionError,
            MemoryError,
        ) as exc:
            raise DnaError(
                f"数据包模块 {module_key} 解码失败：{error_detail(exc)}"
            ) from exc
        return value if isinstance(value, dict) else {"default": value}

    def _candidate(self, path: Path, version: str) -> _PackData:
        data = self._inspect(path, version)
        self._index(data, verify=True)
        if self._stamp(path) != data.stamp:
            raise DnaError("数据包在校验期间发生变化")
        data.verified = True
        return data

    # -------------------------------------------------------------- 数据读取

    @staticmethod
    def _module_id_of(module_key: str) -> str:
        return module_key.removesuffix(".data")

    @staticmethod
    def _base_module_id(module_id: str) -> str:
        head, _, tail = module_id.rpartition(".")
        return head if head and tail in _LOCALE_SUFFIXES else module_id

    @staticmethod
    def _module_locale(module_id: str) -> str:
        tail = module_id.rpartition(".")[-1]
        return tail if tail in _LOCALE_SUFFIXES else "zh"

    def _heavy(self, module_key: str) -> bool:
        return self._base_module_id(self._module_id_of(module_key)) in HEAVY_MODULES

    @staticmethod
    def _remember(cache: OrderedDict, key: str, value: Any, size: int) -> None:
        cache[key] = value
        if len(cache) > size:
            cache.popitem(last=False)

    def _module_value(self, data: _PackData, module_key: str) -> dict:
        """按需读取模块，每次打开独立的短生命周期 ZIP 句柄。"""
        if module_key in data.modules:
            data.modules.move_to_end(module_key)
            return data.modules[module_key]
        name = self._module_file(module_key)
        try:
            with self._open_archive(data.path) as archive:
                info = archive.getinfo(name)
                raw, _ = self._read_member(archive, info, self._member_limit(name))
        except DnaError:
            raise
        except (*_ZIP_ERRORS, KeyError) as exc:
            raise DnaError(
                f"无法读取数据包模块 {module_key}：{error_detail(exc)}"
            ) from exc
        value = self._decode(module_key, raw)
        if not self._heavy(module_key):
            self._remember(data.modules, module_key, value, MODULE_CACHE_SIZE)
        return value

    def _index(self, data: _PackData, *, verify: bool = False) -> dict[str, IndexEntry]:
        if data.index is not None and not verify:
            return data.index

        index: dict[str, IndexEntry] = {}
        duplicates: set[str] = set()
        queryable = False
        try:
            with self._open_archive(data.path) as archive:
                members = self._member_infos(archive)
                unread = members.copy()
                remaining = self._zip_total_limit
                for key, info in data.manifest["modules"].items():
                    names = list(dict.fromkeys(info.get("exports", [])))
                    heavy = self._heavy(key)
                    if heavy:
                        values = {name: None for name in names}
                    else:
                        name = self._module_file(key)
                        raw, size = self._read_member(
                            archive,
                            unread.pop(name),
                            min(remaining, self._member_limit(name)),
                        )
                        remaining -= size
                        module = self._decode(key, raw)
                        self._remember(data.modules, key, module, MODULE_CACHE_SIZE)
                        values = {
                            name: module[name]
                            for name in names
                            if isinstance(module.get(name), (list, dict))
                        }
                    primary = (
                        "default"
                        if "default" in values
                        else (next(iter(values)) if len(values) == 1 else None)
                    )
                    module_id = self._module_id_of(key)
                    # 与以模块名解析时优先采用主导出的行为一致。
                    exports = ([primary] if primary else []) + [
                        name for name in values if name != primary
                    ]
                    for export in exports:
                        value = values[export]
                        dataset_id = (
                            module_id if export == primary else f"{module_id}:{export}"
                        )
                        kind = "array" if isinstance(value, list) else "object"
                        index[dataset_id] = (
                            key,
                            export,
                            kind,
                            None if heavy else len(value),
                        )
                        if (
                            not heavy
                            and export != primary
                            and primary
                            and self._is_duplicate_export(value, values[primary])
                        ):
                            duplicates.add(dataset_id)
                        if verify and not queryable and not heavy and value:
                            queryable = bool(normalize(value))
                if verify:
                    for name, info in unread.items():
                        _, size = self._read_member(
                            archive,
                            info,
                            min(remaining, self._member_limit(name)),
                            retain=False,
                        )
                        remaining -= size
        except DnaError:
            raise
        except (*_ZIP_ERRORS, KeyError, TypeError, RecursionError) as exc:
            raise DnaError(f"无法构建数据包查询索引：{error_detail(exc)}") from exc
        if verify and not queryable:
            raise DnaError("数据包没有可实际查询的记录")
        data.index = index
        data.duplicates = duplicates
        return index

    @staticmethod
    def _is_duplicate_export(left: Any, right: Any) -> bool:
        if type(left) is not type(right) or len(left) != len(right):
            return False
        if isinstance(left, list) and left and left[0] != right[0]:
            return False
        return left == right

    def _active_data(self, *, indexed: bool = False) -> _PackData:
        """读取或恢复活动数据，调用方持有查询缓存锁。"""
        with suppress(OSError):
            if self._stamp(self.cache_dir / STATE_FILE) != self._state_stamp:
                self._load_state()
        data = self._available_data(self.version)
        if data is None:
            self._load_state()
            data = self._data
        if data is None:
            raise DnaError("数据包尚未就绪")
        self._data = data
        if indexed:
            try:
                self._index(data)
            except DnaError:
                # 已安装包也可能在重启后发现模块损坏。
                self._bad_archive = (data.version, data.stamp)
                previous = self._available_data(self.previous_version)
                if previous is None:
                    raise
                self._index(previous)
                self._activate(
                    previous,
                    "",
                    {"checkedAt": self.checked_at, "lastError": self.last_error},
                )
                data = previous
        return data

    def _dataset(self, dataset_id: str) -> LocalDataset:
        with self._cache_lock:
            data = self._active_data(indexed=True)
            if dataset_id in data.datasets:
                data.datasets.move_to_end(dataset_id)
                return data.datasets[dataset_id]
            entry = self._index(data).get(dataset_id)
            if entry is None:
                raise DnaError(f"本地数据包里没有数据集 {dataset_id}")
            module_key, export, kind, _ = entry
            value = self._module_value(data, module_key).get(export)
            if not isinstance(value, (dict, list)):
                raise DnaError(f"数据包模块 {module_key} 缺少可查询导出 {export}")
            dataset = LocalDataset(
                dataset_id,
                self._module_id_of(module_key),
                normalize(value),
                export,
                kind,
            )
            if not self._heavy(module_key):
                self._remember(data.datasets, dataset_id, dataset, DATASET_CACHE_SIZE)
            return dataset

    def _modules_sync(self, data: _PackData) -> list[dict]:
        variants: dict[str, list[str]] = {}
        modules = []
        for key in data.manifest["modules"]:
            module_id = self._module_id_of(key)
            base = self._base_module_id(module_id)
            modules.append((key, module_id, base))
            variants.setdefault(base, []).append(module_id)
        return [
            {
                "id": module_id,
                "label": module_label(module_id),
                "file": self._module_file(key),
                "baseId": base,
                "locale": self._module_locale(module_id),
                "variants": sorted(variants[base]),
            }
            for key, module_id, base in modules
        ]

    def _dataset_rows(self, data: _PackData) -> list[dict]:
        index = self._index(data)
        groups: dict[str, list[str]] = {}
        for dataset_id, (key, _, _, _) in index.items():
            groups.setdefault(self._base_module_id(self._module_id_of(key)), []).append(
                dataset_id
            )
        rows = []
        for dataset_id, (key, export, kind, count) in index.items():
            if dataset_id in data.duplicates:
                continue
            module_id = self._module_id_of(key)
            base = self._base_module_id(module_id)
            label = module_label(module_id)
            if dataset_id != module_id:
                label += f" · {export}"
            rows.append(
                {
                    "id": dataset_id,
                    "module": module_id,
                    "exportName": export,
                    "label": label,
                    "baseId": base,
                    "locale": self._module_locale(module_id),
                    "variants": list(groups[base]),
                    "kind": kind,
                    "count": count,
                }
            )
        return rows

    def datasets_sync(self) -> list[dict]:
        """供同步调用方枚举数据集；翻译表仅使用 manifest 中的导出声明。"""
        with self._cache_lock:
            return self._dataset_rows(self._active_data(indexed=True))

    def _list_modules(self) -> list[dict]:
        with self._cache_lock:
            return self._modules_sync(self._active_data())

    async def modules(self, refresh: bool = False) -> list[dict]:
        return await asyncio.to_thread(self._list_modules)

    async def datasets(self, module: str | None = None) -> list[dict]:
        rows = await asyncio.to_thread(self.datasets_sync)
        if not module:
            return rows
        base = self._base_module_id(module)
        return [row for row in rows if row["baseId"] == base]

    def _resolve_dataset(self, name: str) -> tuple[str, str]:
        raw = (name or "").strip()
        if not raw:
            raise DnaError("必须提供数据集名（dataset）")
        with self._cache_lock:
            data = self._active_data(indexed=True)
            index = self._index(data)
            modules = self._modules_sync(data)
            module_id = next(
                (row["id"] for row in modules if raw in (row["id"], row["label"])), None
            )
            if module_id:
                for dataset_id, (module_key, _, _, _) in index.items():
                    if self._module_id_of(module_key) == module_id:
                        return dataset_id, module_id
            if raw in index:
                return raw, self._module_id_of(index[raw][0])
            rows = self._dataset_rows(data)

        candidates = [
            row
            for row in rows
            if raw.lower() in f"{row['id']} {row['label']} {row['baseId']}".lower()
        ]
        if candidates:
            best = min(
                candidates,
                key=lambda row: (row["id"] != row["baseId"], row["locale"] != "zh"),
            )
            return best["id"], best["module"]
        hint = "、".join(f"{row['id']}（{row['label']}）" for row in rows[:12])
        raise DnaError(f"找不到数据集「{raw}」。可用模块例如：{hint}")

    async def resolve_dataset(self, name: str) -> tuple[str, str]:
        return await asyncio.to_thread(self._resolve_dataset, name)

    async def search(
        self,
        dataset: str,
        query: str | None = None,
        filters: list[dict] | None = None,
        fields: list[str] | None = None,
        limit: int = 5,
        offset: int = 0,
        sort: list[dict] | None = None,
    ) -> dict:
        return await asyncio.to_thread(
            lambda: self._dataset(dataset).search(
                query,
                filters,
                fields,
                max(1, min(int(limit or 5), 50)),
                max(0, int(offset or 0)),
                sort,
            )
        )

    async def record(
        self, dataset: str, key: str, fields: list[str] | None = None
    ) -> dict | None:
        return await asyncio.to_thread(
            lambda: self._dataset(dataset).record(key, fields)
        )

    async def field_names(self, dataset: str, limit: int = 60) -> list[str]:
        return await asyncio.to_thread(
            lambda: self._dataset(dataset).field_names(limit)
        )

    async def field_values(
        self, dataset: str, field: str, limit: int = 50
    ) -> list[dict]:
        return await asyncio.to_thread(
            lambda: self._dataset(dataset).field_values(
                field, max(1, min(int(limit or 50), 200))
            )
        )

    async def npc_names(self, ids: list[int]) -> dict[int, str]:
        unique = [int(value) for value in dict.fromkeys(ids) if value is not None]
        if not unique:
            return {}
        try:
            page = await self.search(
                "npc",
                filters=[{"field": "id", "op": "IN", "value": unique[:200]}],
                fields=["id", "name"],
                limit=min(len(unique), 50),
            )
        except DnaError:
            return {}
        names: dict[int, str] = {}
        for item in page["items"]:
            data = item.get("data")
            if (
                isinstance(data, dict)
                and isinstance(data.get("id"), int)
                and data.get("name")
            ):
                names[data["id"]] = str(data["name"])
        return names
