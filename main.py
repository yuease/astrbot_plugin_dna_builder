"""
AstrBot 插件：DOB 二重螺旋资料库（数据来自 DNA Builder，简称 DOB）。

两条使用路径：

1. 函数工具（主路径）：注册 dna_list_data_modules / dna_search_data / dna_get_entry /
   dna_list_field_values / dna_search_story / dna_read_story，模型在正常对话里按需调用，
   查到的都是资料库里的准确字段，不做记忆式编造；
2. 指令（调试与手查）：/dna 帮助、/dna 模块、/dna 剧情 <关键词>、/dna 详情 <id>、
   /dna 查 <数据集> <关键词>、/dna 条目 <数据集> <key>。

数据源有两种，可在配置里切换（默认 `auto`）：官方数据包（下载一次后本地查询，几乎不请求在线服务）
与 DNA Builder（https://github.com/pa001024/dna-builder）公开的实时在线查询（GraphQL）。
两者都只读，插件不写入任何数据。
"""

from __future__ import annotations

import os
import time
from importlib import import_module
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from .dna import render, story
from .dna.client import (
    DEFAULT_ENDPOINT,
    DnaClient,
    DnaError,
    clip,
    normalize_max_chars,
    public_error,
    public_url,
)
from .dna.gateway import VALID_MODES, DnaGateway
from .dna.pack import DEFAULT_PACK_BASE_URL, DnaPack
from .dna.tools import build_tools

COMMAND_MAX_CHARS = 1500
"""指令回复的字符上限：QQ 单条消息放不下长结果，这里主动截断。"""
MANUAL_UPDATE_COOLDOWN = 30
PLUGIN_NAME = "astrbot_plugin_dna_builder"

HELP_TEXT = (
    "DOB 二重螺旋资料库（数据来自 DNA Builder）：\n"
    "/dna 模块 [关键词] — 列出可查询的模块与数据集\n"
    "/dna 剧情 <关键词> — 跨剧情概要/任务链/语音/档案检索\n"
    "/dna 详情 <任务链id> [台词] — 剧情概要 + 章节信息（加「台词」附带对话原文）\n"
    "/dna 查 <数据集> <关键词> — 结构化检索，例如 /dna 查 char 贝蕾妮卡\n"
    "/dna 条目 <数据集> <key> — 读一条记录的完整字段\n"
    "/dna 数据包 [更新] — 查看状态；加「更新」立即在后台检查新版本\n"
    "直接说需求（例如「芙罗拉的技能是什么」）也可以，模型会自己调用工具查。"
)


@register(
    PLUGIN_NAME,
    "yuease",
    "基于 DOB（DNA Builder）的《二重螺旋》资料库查询：角色/武器/魔之楔等准确数据 + 剧情检索。",
    "1.2.6",
    "https://github.com/yuease/astrbot_plugin_dna_builder",
)
class DnaBuilderPlugin(Star):
    """插件主体：构造客户端、注册函数工具、提供调试指令。"""

    def __init__(self, context: Context, config: Any = None):
        """
        @param context: AstrBot 插件上下文
        @param config: 插件配置（WebUI 的插件配置页；缺省时用默认值）
        """
        super().__init__(context)

        cfg = config or {}
        configured_mode = cfg.get("data_source")
        mode = str("" if configured_mode is None else configured_mode).strip().lower() or "auto"
        if mode not in VALID_MODES:
            raise ValueError(f"未知 data_source：{mode!r}，可用值为 auto、pack、api")
        max_chars = normalize_max_chars(cfg.get("max_chars"))
        self.api = DnaClient(
            endpoint=str(cfg.get("api_endpoint") or DEFAULT_ENDPOINT),
            timeout=cfg.get("timeout") or 20,
            max_chars=max_chars,
            proxy=str(cfg.get("proxy") or ""),
        )

        self.pack: DnaPack | None = None
        if mode != "api":
            self.pack = DnaPack(
                cache_dir=self._pack_cache_dir(),
                base_url=str(cfg.get("pack_base_url") or DEFAULT_PACK_BASE_URL),
                timeout=cfg.get("pack_timeout") or 60,
                refresh_hours=cfg.get("pack_refresh_hours", 12),
                max_mb=cfg.get("pack_max_mb") or 128,
                max_chars=max_chars,
                proxy=str(cfg.get("proxy") or ""),
            )

        self.client = DnaGateway(
            self.api, self.pack, mode=mode, max_chars=max_chars, log=logger
        )
        self.tools = build_tools(self.client)
        self._fallback_tools: list[Any] = []
        self._last_manual_update_at: float | None = None

        if cfg.get("enable_llm_tools", True):
            self._register_llm_tools()
        else:
            logger.info(
                "已按配置跳过函数工具注册（enable_llm_tools=false），/dna 指令仍可用。"
            )

    @staticmethod
    def _pack_cache_dir() -> Path:
        """优先使用宿主数据目录，发现旧安装的缓存时继续复用。"""
        legacy = Path(__file__).resolve().parent / "cache" / "data-pack"
        official = None
        for module_name in ("astrbot.api.star", "astrbot.core.star.star_tools"):
            try:
                star_tools = import_module(module_name).StarTools
                official = Path(star_tools.get_data_dir(PLUGIN_NAME)) / "data-pack"
                break
            except (ImportError, AttributeError, OSError, RuntimeError, TypeError, ValueError):
                continue

        if official is None:
            try:
                paths = import_module("astrbot.core.utils.astrbot_path")
            except ImportError:
                paths = None
            if paths is not None:
                data_path = getattr(paths, "get_astrbot_data_path", None)
                plugin_data_path = getattr(paths, "get_astrbot_plugin_data_path", None)
                if callable(data_path):
                    official = (
                        Path(data_path()) / "plugin_data" / PLUGIN_NAME / "data-pack"
                    )
                elif callable(plugin_data_path):
                    official = Path(plugin_data_path()) / PLUGIN_NAME / "data-pack"

        if official is None and getattr(import_module("astrbot"), "__file__", None):
            root = Path(os.environ.get("ASTRBOT_ROOT") or Path.cwd())
            official = root / "data" / "plugin_data" / PLUGIN_NAME / "data-pack"
        if official is None or (
            not (official / "state.json").is_file() and (legacy / "state.json").is_file()
        ):
            return legacy
        return official

    async def initialize(self):
        """插件加载后启动数据包预热（auto / pack 模式才会真的下载）。"""
        self.client.start_warmup()

    # ------------------------------------------------------------------ 注册

    def _register_llm_tools(self) -> None:
        """把工具挂到 AstrBot 的全局工具表；老版本走兼容路径。"""
        add_llm_tools = getattr(self.context, "add_llm_tools", None)

        if callable(add_llm_tools):
            try:
                add_llm_tools(*self.tools)
                logger.info(
                    "已注册 %d 个 DNA Builder 工具（AstrBot >= 4.5.1 接口）",
                    len(self.tools),
                )

                return
            except Exception:
                logger.exception("add_llm_tools 注册失败，尝试兼容旧接口")

        try:
            manager = self.context.provider_manager.llm_tools
            names = {tool.name for tool in manager.func_list}
            added = []
            for tool in self.tools:
                if tool.name not in names:
                    added.append(tool)
                    names.add(tool.name)
            manager.func_list.extend(added)
            self._fallback_tools.extend(added)
            logger.info("已注册 %d 个 DNA Builder 工具（旧接口）", len(added))
        except Exception:
            logger.exception(
                "注册函数工具失败；/dna 指令仍可用，请在插件配置里检查 AstrBot 版本。"
            )

    # ------------------------------------------------------------------ 指令

    @filter.command("dna")
    async def dna(self, event: AstrMessageEvent):
        """查询《二重螺旋》资料库：/dna 帮助、模块、剧情、详情、查、条目。"""
        async for result in self._dispatch(event):
            yield result

    @filter.command("螺旋")
    async def dna_cn(self, event: AstrMessageEvent):
        """《二重螺旋》资料库查询（/dna 的中文别名）。"""
        async for result in self._dispatch(event):
            yield result

    async def _dispatch(self, event: AstrMessageEvent):
        """解析指令并回复；任何异常都转成可读文本，不让插件崩掉。"""
        try:
            text = await self._handle(self._extract_argument(event.message_str or ""))
        except DnaError as exc:
            text = f"查询失败：{public_error(str(exc))}"
        except Exception:
            logger.exception("dna 指令处理失败")
            text = "处理出错，请稍后重试或查看后台日志。"

        yield event.plain_result(clip(text, min(COMMAND_MAX_CHARS, self.client.max_chars)))

    @staticmethod
    def _extract_argument(message: str) -> str:
        """去掉开头的指令词，只留参数部分。"""
        parts = (message or "").strip().split(maxsplit=1)
        if not parts:
            return ""

        head = parts[0].lstrip("/／").lower()
        if head in ("dna", "螺旋"):
            return parts[1].strip() if len(parts) > 1 else ""

        return " ".join(parts).strip()

    async def _handle(self, argument: str) -> str:
        """
        指令分发。

        @param argument: 指令后面的参数
        @return: 回复文本
        """
        if not argument or argument in ("帮助", "help", "-h", "--help"):
            return HELP_TEXT

        head, _, rest = argument.partition(" ")
        rest = rest.strip()

        if head in ("模块", "modules", "module"):
            modules = await self.client.modules()
            datasets = await self.client.datasets()

            return render.render_modules(modules, datasets, keyword=rest, limit=30)

        if head in ("剧情", "story"):
            if not rest:
                return "用法：/dna 剧情 <关键词>，例如 /dna 剧情 贝蕾妮卡"

            return await story.search_story(self.client, rest, scope="all", limit=3)

        if head in ("详情", "read"):
            parts = rest.split()
            if not parts:
                return "用法：/dna 详情 <任务链id> [台词]，例如 /dna 详情 100101 台词"

            return await story.read_story(
                self.client,
                parts[0],
                include_dialogue=len(parts) > 1
                and parts[1] in ("台词", "对话", "dialog"),
                max_dialogues=10,
            )

        if head in ("查", "search"):
            dataset, _, keyword = rest.partition(" ")
            if not dataset:
                return "用法：/dna 查 <数据集> <关键词>，例如 /dna 查 char 芙罗拉"

            dataset_id, _module = await self.client.resolve_dataset(dataset)
            page = await self.client.search(dataset_id, query=keyword.strip(), limit=5)

            return render.render_page(page)

        if head in ("条目", "entry", "get"):
            dataset, _, key = rest.partition(" ")
            if not dataset or not key.strip():
                return "用法：/dna 条目 <数据集> <key>，例如 /dna 条目 weapon 21001"

            dataset_id, _module = await self.client.resolve_dataset(dataset)
            record = await self.client.record(dataset_id, key.strip())

            return render.render_record(record, dataset_id, key.strip())

        if head in ("数据包", "pack", "数据源", "source"):
            return self._pack_status(
                force=rest.lower() in ("更新", "update", "refresh")
            )

        # 默认把整段当成剧情关键词，最贴近日常问法
        return await story.search_story(self.client, argument, scope="all", limit=3)

    def _pack_status(self, force: bool = False) -> str:
        """
        数据源与本地数据包状态；触发到期检查，force 可忽略更新间隔。

        @return: 状态文本
        """
        retry_in = 0
        if force and self.pack is not None:
            now = time.monotonic()
            last = self._last_manual_update_at
            if last is not None and now - last < MANUAL_UPDATE_COOLDOWN:
                retry_in = MANUAL_UPDATE_COOLDOWN - int(now - last)
            else:
                self._last_manual_update_at = now
        if not retry_in:
            self.client.start_warmup(force=force)
        status = self.client.status()
        lines = [
            f"数据源模式：{status['mode']}（当前使用：{status['active']}）",
            f"实时在线查询：{public_url(status['endpoint'])}",
        ]
        if retry_in:
            lines.append(f"刚发起过更新，请 {retry_in} 秒后再试。")

        pack = status.get("pack")
        if not pack:
            lines.append("本地数据包：未启用（data_source=api）")

            return "\n".join(lines)

        if pack["ready"]:
            lines.append(
                f"本地数据包：已就绪 v{pack['version']}（构建于 {pack['builtAt'][:10]}，{pack['sizeMB']} MB）"
            )
            if status.get("downloading"):
                stage = pack.get("updateStage") or "准备检查"
                lines.append(f"正在后台更新：{stage}，完成后自动使用新版本。")
        elif status.get("downloading"):
            lines.append("本地数据包：下载中…（完成后自动切换为本地查询）")
        else:
            lines.append("本地数据包：未就绪")

        if pack.get("lastError"):
            lines.append(f"最近错误：{public_error(pack['lastError'], pack['cacheDir'])}")

        return "\n".join(lines)

    # ---------------------------------------------------------------- 生命周期

    async def terminate(self):
        """插件卸载 / 停用时释放 HTTP 连接。"""
        if self._fallback_tools:
            try:
                tools = self.context.provider_manager.llm_tools.func_list
                added_ids = {id(tool) for tool in self._fallback_tools}
                tools[:] = [tool for tool in tools if id(tool) not in added_ids]
                self._fallback_tools.clear()
            except Exception:
                logger.exception("清理旧接口注册的资料库工具失败")
        try:
            await self.client.aclose()
        except Exception:
            logger.exception("关闭资料库连接失败")
