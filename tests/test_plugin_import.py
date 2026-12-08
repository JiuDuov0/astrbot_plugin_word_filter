import importlib
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


class PluginImportTests(unittest.TestCase):
    def test_plugin_imports_sibling_module_as_package(self):
        plugin_dir = Path(__file__).resolve().parents[1]
        package_name = "test_word_filter_plugin_package"
        package = types.ModuleType(package_name)
        package.__path__ = [str(plugin_dir)]

        astrbot = types.ModuleType("astrbot")
        api = types.ModuleType("astrbot.api")
        api.logger = object()
        event = types.ModuleType("astrbot.api.event")
        event.AstrMessageEvent = object
        event.filter = types.SimpleNamespace(
            llm_tool=lambda **kwargs: lambda function: function,
            event_message_type=lambda *args, **kwargs: lambda function: function,
            on_astrbot_loaded=lambda *args, **kwargs: lambda function: function,
            EventMessageType=types.SimpleNamespace(ALL=object()),
        )
        star = types.ModuleType("astrbot.api.star")
        star.Context = object
        star.Star = object
        util = types.ModuleType("astrbot.api.util")
        util.get_astrbot_plugin_data_path = lambda: None
        web = types.ModuleType("astrbot.api.web")
        web.error_response = web.file_response = web.json_response = lambda *a, **k: None
        web.stream_response = lambda *a, **k: None
        web.request = object()
        modules = {
            package_name: package,
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.star": star,
            "astrbot.api.util": util,
            "astrbot.api.web": web,
        }
        path = [
            entry for entry in sys.path
            if Path(entry or ".").resolve() != plugin_dir
        ]
        with patch.dict(sys.modules, modules), patch.object(sys, "path", path):
            sys.modules.pop("word_filter", None)
            plugin = importlib.import_module(f"{package_name}.main")
            self.assertEqual(plugin.RuleMatcher.__module__, f"{package_name}.word_filter")


if __name__ == "__main__":
    unittest.main()
