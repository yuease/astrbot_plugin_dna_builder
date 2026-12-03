"""
DNA Builder 数据访问层。

数据来自 DNA Builder（简称 DOB，https://github.com/pa001024/dna-builder）对外提供的
公开 GraphQL 服务，本模块只做「查询 + 元信息缓存 + 数据集名解析」，不依赖 AstrBot，
方便脱离机器人单独测试（见 tests/selftest.py）。

服务能力（均取自 server/src/db/mod/gameData.ts 的 schema）：

- gameDataModules：可查询的模块列表（对应 src/data/d/*.data.ts），不加载数据，很轻；
- gameDataSets：模块下的数据集（含记录数、语言变体）；
- gameData(input)：主力检索，支持 where 过滤、search 全文、sort 排序、fields 投影、分页；
- gameDataRecord：按 key 取单条完整记录；
- gameDataFields / gameDataFieldValues：字段清单与某字段的去重取值（做筛选项用）。
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from .store import project

DEFAULT_ENDPOINT = "https://api.dna-builder.cn/graphql"
"""DNA Builder 公开 GraphQL 服务；可在插件配置里用 api_endpoint 覆盖。"""

META_TTL = 1800.0
"""模块 / 数据集元信息的进程内缓存时长（秒）。"""

ALLOWED_FILTER_OPS = ("EQ", "NE", "CONTAINS", "IN", "EXISTS")
"""服务端支持的过滤算子（GameDataFilterOp 枚举）。"""

Q_MODULES = """
query { gameDataModules { id label file baseId locale variants } }
"""

Q_SETS = """
query($module: String) {
  gameDataSets(module: $module) {
    id module exportName label baseId locale variants kind count
  }
}
"""

Q_SEARCH = """
query($input: GameDataQuery!) {
  gameData(input: $input) { dataset total offset limit count items { key data } }
}
"""

Q_RECORD = """
query($dataset: String!, $key: String!) {
  gameDataRecord(dataset: $dataset, key: $key) { key data }
}
"""

Q_FIELDS = """
query($dataset: String!, $limit: Int) {
  gameDataFields(dataset: $dataset, limit: $limit)
}
"""

Q_FIELD_VALUES = """
query($dataset: String!, $field: String!, $limit: Int) {
  gameDataFieldValues(dataset: $dataset, field: $field, limit: $limit) { value count }
}
"""


class DnaError(RuntimeError):
    """资料库查询失败（网络、协议或参数问题）。"""


def public_url(url: str) -> str:
    """生成可在聊天中显示的地址。"""
    try:
        parts = urlsplit(url)
        if len(parts.scheme) < 2 or parts.scheme == "file" or not parts.hostname:
            return "（地址已隐藏）"
        return urlunsplit(
            (parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", "")
        )
    except ValueError:
        return "（地址已隐藏）"


def public_error(text: str, *local_paths: str) -> str:
    """隐藏异常中的 URL 凭据和本机绝对路径。"""
    parts = re.split(
        r"""([a-z][a-z0-9+.-]*://[^\s<>"'，。；]+)""", text, flags=re.I
    )
    for index, part in enumerate(parts):
        if index % 2:
            parts[index] = public_url(part)
            continue
        for path in local_paths:
            if len(path) > 1:
                for form in {path, path.replace("\\", "/"), path.replace("/", "\\")}:
                    part = re.sub(re.escape(form), "（本机路径已隐藏）", part, flags=re.I)
        parts[index] = re.sub(
            r"""(['"])(?:[a-z]:[\\/]|\\\\|/)[^\r\n]*?\1"""
            r"""|(?<![\w/])(?:[a-z]:[\\/]|\\\\)[^\s'"<>()\[\]「」（）：:；，。;]+"""
            r"""|(?<![\w/])/(?:[^/\s'"<>()\[\]「」（）：:；，。;]+/)+[^/\s'"<>()\[\]「」（）：:；，。;]+""",
            "（本机路径已隐藏）",
            part,
            flags=re.I,
        )
    return "".join(parts)


def dumps(value: Any) -> str:
    """把对象序列化成紧凑 JSON（保留中文，不转义）。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def clip(text: str, limit: int) -> str:
    """按字符数截断文本，超出时在末尾标注。"""
    if limit <= 0 or len(text) <= limit:
        return text

    marker = f"…（已截断，原文 {len(text)} 字）"
    return text[: limit - len(marker)] + marker if limit > len(marker) else text[:limit]


def normalize_max_chars(value: Any) -> int:
    try:
        return max(500, int(value or 2600))
    except (TypeError, ValueError, OverflowError):
        return 2600


async def bounded_chunks(
    response: httpx.Response, limit: int, label: str
) -> AsyncIterator[bytes]:
    """读取未压缩 HTTP 响应，在交付每块前检查体积。"""
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise DnaError(f"{label}返回了不支持的 Content-Encoding")
    try:
        length = int(response.headers.get("content-length", ""))
    except ValueError:
        length = 0
    if length > limit:
        raise DnaError(f"{label}超过上限（{limit} 字节）")
    if response.is_stream_consumed:
        # 某些 transport 会直接返回已缓冲的响应。
        body = response.content
        if len(body) > limit:
            raise DnaError(f"{label}超过上限（{limit} 字节）")
        if body:
            yield body
        return
    size = 0
    async for chunk in response.aiter_raw():
        size += len(chunk)
        if size > limit:
            raise DnaError(f"{label}超过上限（{limit} 字节）")
        if chunk:
            yield chunk


async def read_bounded(response: httpx.Response, limit: int, label: str) -> bytearray:
    body = bytearray()
    async for chunk in bounded_chunks(response, limit, label):
        body.extend(chunk)
    return body


def _response_list(data: dict, key: str, item_type: type) -> list:
    value = data.get(key)
    if not isinstance(value, list) or any(
        not isinstance(item, item_type) for item in value
    ):
        raise DnaError(f"资料库响应字段 {key} 结构异常")
    return value


def _metadata_rows(data: dict, key: str) -> list[dict]:
    rows = _response_list(data, key, dict)
    for row in rows:
        if not isinstance(row.get("id"), str) or not row["id"] or any(
            row.get(field) is not None and not isinstance(row[field], str)
            for field in ("label", "module", "baseId", "locale")
        ):
            raise DnaError(f"资料库响应字段 {key} 包含非法元数据")
    return rows


class DnaClient:
    """DNA Builder GraphQL 客户端（异步、带元信息缓存）。"""

    def __init__(
        self,
        endpoint: str = DEFAULT_ENDPOINT,
        timeout: float = 20.0,
        max_chars: int = 2600,
        proxy: str = "",
    ) -> None:
        """
        @param endpoint: GraphQL 服务地址
        @param timeout: 单次请求超时（秒）
        @param max_chars: 单次工具返回给模型的字符上限
        @param proxy: 可选 HTTP 代理地址
        """
        self.endpoint = (endpoint or DEFAULT_ENDPOINT).strip()
        self.timeout = max(3.0, float(timeout or 20.0))
        self.max_chars = normalize_max_chars(max_chars)
        self.proxy = (proxy or "").strip()

        self._http: httpx.AsyncClient | None = None
        self._modules: list[dict] | None = None
        self._modules_at = 0.0
        self._sets: dict[str, list[dict]] = {}
        self._all_sets: list[dict] | None = None

    # ---------------------------------------------------------------- 基础请求

    async def _client(self) -> httpx.AsyncClient:
        """懒加载并复用 httpx 客户端（不要每个请求都新建连接）。"""
        if self._http is None or self._http.is_closed:
            kwargs: dict[str, Any] = {
                "timeout": httpx.Timeout(self.timeout),
                "headers": {
                    "Content-Type": "application/json",
                    "User-Agent": "astrbot-plugin-dna-builder/1.2.7",
                },
            }
            if self.proxy:
                kwargs["proxy"] = self.proxy
            self._http = httpx.AsyncClient(**kwargs)

        return self._http

    async def aclose(self) -> None:
        """插件卸载时释放连接。"""
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
        self._http = None

    async def gql(self, query: str, variables: dict[str, Any] | None = None) -> dict:
        """
        执行一次 GraphQL 查询。

        @param query: GraphQL 文档
        @param variables: 变量表
        @return: data 字段（可能为空字典）
        @raises DnaError: 网络失败、非 200、或响应里带 errors
        """
        client = await self._client()

        try:
            async with client.stream(
                "POST",
                self.endpoint,
                json={"query": query, "variables": variables or {}},
                headers={"Accept-Encoding": "identity"},
            ) as response:
                if response.status_code != 200:
                    raise DnaError(f"资料库返回 HTTP {response.status_code}")
                body = await read_bounded(response, 16 << 20, "资料库响应")
        except httpx.HTTPError as exc:
            raise DnaError(f"连接资料库失败：{exc}") from exc

        try:
            payload = json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise DnaError("资料库返回了非 JSON 响应") from exc

        if not isinstance(payload, dict):
            raise DnaError("资料库响应必须是对象")
        errors = payload.get("errors")
        if errors is not None and not isinstance(errors, list):
            raise DnaError("资料库响应的 errors 字段结构异常")
        if errors:
            first = errors[0]
            message = first.get("message") if isinstance(first, dict) else first
            if not isinstance(message, str) or not message:
                message = "未知错误"
            raise DnaError(f"资料库查询出错：{message}")
        data = payload.get("data")
        if data is not None and not isinstance(data, dict):
            raise DnaError("资料库响应的 data 字段结构异常")
        return data if data is not None else {}

    # ------------------------------------------------------------ 元信息与解析

    async def modules(self, refresh: bool = False) -> list[dict]:
        """取全部数据模块（带缓存）。"""
        now = time.monotonic()

        if (
            not refresh
            and self._modules is not None
            and now - self._modules_at < META_TTL
        ):
            return self._modules

        data = await self.gql(Q_MODULES)
        modules = _metadata_rows(data, "gameDataModules")
        self._modules = modules
        self._modules_at = now
        self._all_sets = None
        self._sets.clear()

        return modules

    async def datasets(self, module: str | None = None) -> list[dict]:
        """取数据集列表；module 为空时返回全部模块的数据集（含语言变体，较大）。"""
        if module:
            cached = self._sets.get(module)
            if cached is not None:
                return cached

            sets = _metadata_rows(
                await self.gql(Q_SETS, {"module": module}), "gameDataSets"
            )
            self._sets[module] = sets

            return sets

        if self._all_sets is None:
            self._all_sets = _metadata_rows(
                await self.gql(Q_SETS, {"module": None}), "gameDataSets"
            )

        return self._all_sets

    async def resolve_dataset(self, name: str) -> tuple[str, str]:
        """
        把用户/模型给的名字解析成 (数据集 id, 模块 id)。

        支持三种写法：数据集 id（questchain）、模块 id（char / mod / weapon）、中文模块名（角色 / 魔之楔）。
        语言变体（quest.en 之类）不会自动选中，永远优先中文基准数据集。

        @param name: 数据集 id 或模块 id / 名称
        @return: (dataset_id, module_id)
        @raises DnaError: 无法唯一定位时，错误信息里给出候选
        """
        raw = (name or "").strip()
        if not raw:
            raise DnaError(
                "必须提供数据集名（dataset），例如 char / weapon / mod / questchain"
            )

        modules = await self.modules()
        by_id = {m["id"]: m for m in modules}
        lowered = raw.lower()

        # 1) 模块 id / 模块中文名精确命中 → 用该模块的基准数据集
        module_id = None
        if raw in by_id:
            module_id = raw
        else:
            for m in modules:
                if (m.get("label") or "").strip() == raw:
                    module_id = m["id"]
                    break

        if module_id:
            sets = await self.datasets(module_id)
            if not sets:
                raise DnaError(f"模块 {module_id} 下没有可查询的数据集")

            base = next((s for s in sets if s.get("id") == module_id), sets[0])

            return base["id"], module_id

        # 2) 数据集 id 精确命中（含语言变体）
        for s in await self.datasets():
            if s.get("id") == raw:
                return s["id"], s.get("module") or s["id"]

        # 3) 模糊匹配：id / label / baseId 里包含关键词
        candidates: list[dict] = []
        for s in await self.datasets():
            haystack = " ".join(
                str(s.get(field) or "") for field in ("id", "label", "baseId", "module")
            ).lower()
            if lowered in haystack:
                candidates.append(s)

        # 语言变体优先级最低，避免解析出 quest.en 这种
        candidates.sort(
            key=lambda s: (s.get("id") != s.get("baseId"), s.get("locale") != "zh")
        )

        if candidates:
            best = candidates[0]

            return best["id"], best.get("module") or best["id"]

        hint = "、".join(f"{m['id']}（{m.get('label')}）" for m in modules[:12])
        raise DnaError(
            f"找不到数据集「{raw}」。可用模块例如：{hint}。可先用 dna_list_data_modules 查看全部。"
        )

    # ------------------------------------------------------------------ 查询类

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
        """
        统一检索（对应 gameData 查询）。

        @param dataset: 数据集 id
        @param query: 跨字段全文匹配关键词
        @param filters: 精确过滤条件，形如 [{"field": "charId", "op": "EQ", "value": 1101}]
        @param fields: 只返回这些顶层字段（降噪、控制体积）
        @param limit: 单页条数（1-50）
        @param offset: 分页偏移
        @param sort: 排序规则，形如 [{"field": "id", "order": "ASC"}]
        @return: GameDataPage（dataset / total / items ...）
        """
        payload: dict[str, Any] = {
            "dataset": dataset,
            "limit": max(1, min(int(limit or 5), 50)),
            "offset": max(0, int(offset or 0)),
        }

        if query and query.strip():
            payload["search"] = query.strip()
        if filters:
            payload["where"] = filters
        if fields:
            payload["fields"] = fields
        if sort:
            payload["sort"] = sort

        data = await self.gql(Q_SEARCH, {"input": payload})

        page = data.get("gameData")
        if not isinstance(page, dict):
            raise DnaError("资料库响应字段 gameData 结构异常")
        items = _response_list(page, "items", dict)
        if any(
            not isinstance(item.get("key"), str) or "data" not in item for item in items
        ):
            raise DnaError("资料库响应字段 gameData 包含非法记录")
        return page

    async def record(
        self, dataset: str, key: str, fields: list[str] | None = None
    ) -> dict | None:
        """
        按 key 取单条记录；不存在时返回 None。命中后可做字段投影。

        @param dataset: 数据集 id
        @param key: 记录键（id / 名称 / name / Map 键）
        @param fields: 可选的字段投影
        @return: {"key": ..., "data": ...} 或 None
        """
        data = await self.gql(Q_RECORD, {"dataset": dataset, "key": str(key)})
        record = data.get("gameDataRecord")
        if record is None and "gameDataRecord" in data:
            return None
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("key"), str)
            or "data" not in record
        ):
            raise DnaError("资料库响应字段 gameDataRecord 结构异常")
        return {**record, "data": project(record["data"], fields)} if fields else record

    async def field_names(self, dataset: str, limit: int = 60) -> list[str]:
        """取数据集的顶层字段名。"""
        data = await self.gql(Q_FIELDS, {"dataset": dataset, "limit": limit})

        return _response_list(data, "gameDataFields", str)

    async def field_values(
        self, dataset: str, field: str, limit: int = 50
    ) -> list[dict]:
        """取某字段的去重取值与出现次数（做筛选项用）。"""
        data = await self.gql(
            Q_FIELD_VALUES, {"dataset": dataset, "field": field, "limit": limit}
        )

        return _response_list(data, "gameDataFieldValues", dict)

    async def npc_names(self, ids: list[int]) -> dict[int, str]:
        """
        批量把 NPC id 解析成名字（剧情台词里用）。失败时返回空表，调用方回退成显示 id。

        @param ids: NPC id 列表
        @return: {npc_id: 名字}
        """
        unique = [int(i) for i in dict.fromkeys(ids) if i is not None]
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
        for item in page.get("items") or []:
            data = item.get("data")
            if (
                isinstance(data, dict)
                and isinstance(data.get("id"), int)
                and data.get("name")
            ):
                names[data["id"]] = str(data["name"])

        return names
