import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
GAMES = [
    {
        "title": "预告游戏",
        "is_free_now": False,
        "free_start": "2027/01/07",
        "free_end": "2027/01/14",
        "original_price_desc": "¥68",
    },
    {
        "title": "PAYDAY 3",
        "is_free_now": True,
        "free_end": "2027/01/07",
        "original_price_desc": "¥99",
        "link": "https://store.epicgames.com/store/zh-CN/p/payday-3",
    },
]


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 30, 16, tzinfo=timezone.utc).astimezone(tz)


class _Chain:
    def __init__(self, chain):
        self.chain = chain
        self.use_t2i_ = None

    def use_t2i(self, enabled):
        self.use_t2i_ = enabled
        return self


class _Star:
    def __init__(self, context):
        self.context = context


def _load_plugin(data_dir):
    def decorator(*args):
        return lambda handler: handler

    api = SimpleNamespace(
        logger=Mock(),
        AstrBotConfig=dict,
        event=SimpleNamespace(
            filter=SimpleNamespace(command=decorator, on_astrbot_loaded=decorator),
            AstrMessageEvent=object,
            MessageChain=_Chain,
        ),
        star=SimpleNamespace(
            Star=_Star,
            Context=object,
            StarTools=SimpleNamespace(get_data_dir=lambda name: data_dir),
        ),
        message_components=SimpleNamespace(
            Plain=str, Image=bytes, BaseMessageComponent=object
        ),
    )
    modules = {
        "astrbot": SimpleNamespace(api=api),
        "astrbot.api": api,
        "astrbot.api.event": api.event,
        "astrbot.api.star": api.star,
        "astrbot.api.message_components": api.message_components,
        "aiohttp": SimpleNamespace(ClientSession=object),
        "croniter": SimpleNamespace(croniter=None),
    }
    with patch.dict(sys.modules, modules):
        spec = importlib.util.spec_from_file_location("epic_plugin", ROOT / "main.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module.datetime = _Clock
    module.HAS_PILLOW = True
    return module.EpicFreeGamePlugin


class MessageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.plugin_class = _load_plugin(Path(directory.name))
        self.context = SimpleNamespace(
            get_config=lambda: {"timezone": "Asia/Shanghai"},
            send_message=AsyncMock(return_value=True),
        )
        self.event = SimpleNamespace(
            chain_result=_Chain, plain_result=lambda s: _Chain([s])
        )
        self.config = {key: item["default"] for key, item in SCHEMA.items()}
        self.config.update(show_loading_message=False, push_targets=["a", "a", "b"])

    def _plugin(self, **options):
        plugin = self.plugin_class(self.context, {**self.config, **options})
        plugin._fetch_games = AsyncMock(return_value=GAMES)
        plugin._render_games_api = AsyncMock(return_value=b"api")
        plugin._render_games_local = AsyncMock(return_value=b"local")
        return plugin

    async def _query(self, plugin):
        (result,) = [reply async for reply in plugin.cmd_epic(self.event)]
        self.assertIs(result.use_t2i_, False)
        return result.chain

    def test_text_formats_keep_dates_order_and_optional_store_links(self):
        header = "【Epic 免费游戏】2026.12.31\n"
        url = "https://store.epicgames.com/p/payday-3"
        compact = "1. 《PAYDAY 3》{link}\n2. 《预告游戏》（即将免费）"
        detailed = (
            "1. 《PAYDAY 3》\n正在免费，截止 2027/01/07\n原价 ¥99{link}\n\n"
            "2. 《预告游戏》\n即将免费，2027/01/07 至 2027/01/14\n原价 ¥68"
        )
        formats = {
            "简洁（带链接）": compact.format(link=" " + url),
            "简洁（不带链接）": compact.format(link=""),
            "详细（带链接）": detailed.format(link="\n" + url),
            "详细（不带链接）": detailed.format(link=""),
        }
        self.assertCountEqual(formats, SCHEMA["text_format"]["options"])
        for name, body in formats.items():
            with self.subTest(name=name):
                plugin = self._plugin(text_format=name)
                self.assertEqual(plugin._format_games_as_text(GAMES), header + body)

    async def test_query_and_cached_push_share_content_and_render_once_per_batch(self):
        text = self._plugin()._format_games_as_text(GAMES)
        contents = {
            "文字消息": [text],
            "图片消息": [b"api"],
            "文字和图片": [text, b"api"],
            "图片和文字": [b"api", text],
        }
        self.assertCountEqual(contents, SCHEMA["message_content"]["options"])
        for content, expected in contents.items():
            with self.subTest(content=content):
                plugin = self._plugin(message_content=content)
                plugin.cache_path.unlink(missing_ok=True)
                self.context.send_message.reset_mock()
                self.assertEqual(await self._query(plugin), expected)
                await plugin._cron_push()
                await plugin._cron_push()
                calls = self.context.send_message.await_args_list
                self.assertCountEqual([call.args[0] for call in calls], ["a", "b"])
                for call in calls:
                    self.assertEqual(call.args[1].chain, expected)
                    self.assertIs(call.args[1].use_t2i_, False)
                self.assertEqual(
                    plugin._render_games_api.await_count, 2 if b"api" in expected else 0
                )
                plugin._render_games_local.assert_not_awaited()

    async def test_renderer_selection_and_failure_in_combined_mode(self):
        text = self._plugin(text_format="详细（不带链接）")._format_games_as_text(GAMES)
        for content, expected in [
            ("文字和图片", [text, b"local"]),
            ("图片和文字", [b"local", text]),
        ]:
            with self.subTest(content=content):
                plugin = self._plugin(
                    message_content=content,
                    text_format="详细（不带链接）",
                    enable_cache=False,
                )
                self.context.send_message.reset_mock()
                plugin._render_games_api.side_effect = RuntimeError("API unavailable")
                self.assertEqual(await self._query(plugin), expected)
                plugin.render_mode = "本地渲染"
                self.assertEqual(await self._query(plugin), expected)
                plugin._render_games_api.assert_awaited_once()
                plugin.render_mode = "API渲染"
                self.assertEqual(await self._query(plugin), [text])
                await plugin._cron_push()
                self.assertEqual(self.context.send_message.await_count, 2)
                for call in self.context.send_message.await_args_list:
                    self.assertEqual(call.args[1].chain, [text])
                self.assertEqual(plugin._render_games_local.await_count, 2)

    async def test_image_only_failure_keeps_manual_fallback_and_scheduled_retry(self):
        plugin = self._plugin(render_mode="API渲染", text_format="简洁（不带链接）")
        plugin._render_games_api.side_effect = RuntimeError("API unavailable")
        (text,) = await self._query(plugin)
        self.assertIn("渲染失败", text)
        self.assertNotIn("https://", text)
        with self.assertRaisesRegex(RuntimeError, "API unavailable"):
            await plugin._cron_push()
        self.context.send_message.assert_not_awaited()
        self.assertFalse(plugin.cache_path.exists())

    def test_legacy_text_mode_is_migrated_once_even_with_schema_defaults(self):
        class Config(dict):
            save_config = Mock()

        self.assertCountEqual(
            SCHEMA["render_mode"]["options"], ["自动", "API渲染", "本地渲染"]
        )
        config = Config(self.config, render_mode="纯文字")
        plugin = self.plugin_class(self.context, config)
        self.assertEqual(plugin.message_content, "文字消息")
        self.assertEqual(config["message_content"], "文字消息")
        self.assertEqual(config["render_mode"], "自动")
        config["message_content"] = "文字和图片"
        reloaded = self.plugin_class(self.context, config)
        self.assertEqual(reloaded.message_content, "文字和图片")
        config.save_config.assert_called_once()
