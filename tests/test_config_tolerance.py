"""Config loading tolerates keys and sections it does not know (issue #22).

A config file written for a newer image than the one running (or a typo)
used to abort startup with ``TypeError: unexpected keyword argument``. The
loader now ignores the unknown key, applies the built-in default and warns,
so a mismatched examples/config pair never stops the service.
"""

import io
import logging
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

from app.config import ForageConfig, load_config, _main

CONFIG = """
server:
  port: 4000
  max_inflight: 64        # unknown to an older image, known here
  not_a_real_key: 1
cache:
  search:
    ttl: 120
    bogus: true
search:
  engines: [google]
  made_up: 3
extract:
  domain_overrides:
    example.com:
      full_text: true
      unknown_override_key: x
browser:
  search:
    retries: 1
    nonexistent: 2
auth:
  enabled: false
  extra: 1
metrics:
  enabled: true
totally_unknown_section:
  a: 1
"""


class UnknownKeyToleranceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.yaml"
        self.path.write_text(CONFIG, encoding="utf-8")

    def test_unknown_keys_are_ignored_and_known_ones_apply(self):
        with self.assertLogs("app.config", level="WARNING") as logs:
            config = load_config(str(self.path))
        self.assertEqual(config.server.port, 4000)
        self.assertEqual(config.cache.search.ttl, 120)
        self.assertEqual(config.search.engines, ("google",))
        self.assertEqual(config.browser.search.retries, 1)
        self.assertTrue(config.extract.domain_overrides[0].full_text)
        joined = "\n".join(logs.output)
        for key in ("server.not_a_real_key", "cache.search.bogus", "search.made_up",
                    "browser.search.nonexistent", "auth.extra", "totally_unknown_section"):
            self.assertIn(key, joined)
        self.assertIn("domain_overrides[example.com]", joined)

    def test_unknown_key_falls_back_to_the_builtin_default(self):
        path = Path(self.tmp.name) / "partial.yaml"
        path.write_text("server:\n  max_inflight: 8\n  futuristic_knob: true\n", encoding="utf-8")
        with self.assertLogs("app.config", level="WARNING"):
            config = load_config(str(path))
        self.assertEqual(config.server.max_inflight, 8)
        self.assertEqual(config.cache.extract.ttl, 3600)  # built-in default, untouched

    def test_bad_section_type_still_fails_loudly(self):
        path = Path(self.tmp.name) / "broken.yaml"
        path.write_text("server: [1, 2]\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_config(str(path))


class EffectiveConfigDumpTest(unittest.TestCase):
    def test_to_dict_round_trips_through_the_loader(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "config.yaml"
        path.write_text(CONFIG, encoding="utf-8")
        with self.assertLogs("app.config", level="WARNING"):
            first = load_config(str(path))
        dumped = first.to_dict()
        self.assertNotIn("source_path", dumped)
        self.assertEqual(list(dumped["extract"]["domain_overrides"]), ["example.com"])
        again_path = Path(tmp.name) / "again.yaml"
        again_path.write_text(yaml.safe_dump(dumped, sort_keys=False), encoding="utf-8")
        second = load_config(str(again_path))
        self.assertEqual(ForageConfig.to_dict(first), ForageConfig.to_dict(second))

    def test_cli_prints_yaml_including_defaults(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "config.yaml"
        path.write_text("server:\n  port: 4000\n", encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            code = _main(["--path", str(path)])
        self.assertEqual(code, 0)
        dumped = yaml.safe_load(out.getvalue())
        self.assertEqual(dumped["server"]["port"], 4000)
        self.assertEqual(dumped["browser"]["engine"], "scrapling")
        self.assertIn("metrics", dumped)


class FlaresolverrEnvOverrideTest(unittest.TestCase):
    """FORAGE_FLARESOLVERR_URL wins over browser.flaresolverr_url in the file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.yaml"
        self.path.write_text(
            "browser:\n  flaresolverr_url: http://from-yaml:8191\n", encoding="utf-8"
        )

    def test_env_var_overrides_the_yaml_value(self):
        with mock.patch.dict(os.environ, {"FORAGE_FLARESOLVERR_URL": "http://from-env:8191"}):
            config = load_config(str(self.path))
        self.assertEqual(config.browser.flaresolverr_url, "http://from-env:8191")

    def test_env_var_set_to_empty_disables_the_solver(self):
        with mock.patch.dict(os.environ, {"FORAGE_FLARESOLVERR_URL": ""}):
            config = load_config(str(self.path))
        self.assertEqual(config.browser.flaresolverr_url, "")

    def test_no_env_var_keeps_the_yaml_value(self):
        with mock.patch.dict(os.environ, {}):
            os.environ.pop("FORAGE_FLARESOLVERR_URL", None)
            config = load_config(str(self.path))
        self.assertEqual(config.browser.flaresolverr_url, "http://from-yaml:8191")


class ToolNameEnvOverrideTest(unittest.TestCase):
    """FORAGE_SEARCH_NAME / FORAGE_EXTRACT_NAME (and aliases) rename the MCP tools."""

    TOOL_ENV_KEYS = (
        "FORAGE_SEARCH_NAME",
        "FORAGE_EXTRACT_NAME",
        "FORAGE_TOOL_SEARCH_NAME",
        "FORAGE_TOOL_EXTRACT_NAME",
        "FORAGE_SEARCH_TOOL_NAME",
        "FORAGE_EXTRACT_TOOL_NAME",
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.yaml"
        # Empty file: the built-in defaults apply unless something overrides.
        self.path.write_text("", encoding="utf-8")

    def test_env_vars_rename_the_tools(self):
        env = {"FORAGE_SEARCH_NAME": "search", "FORAGE_EXTRACT_NAME": "fetch"}
        with mock.patch.dict(os.environ, env):
            config = load_config(str(self.path))
        self.assertEqual(config.tools.search_name, "search")
        self.assertEqual(config.tools.extract_name, "fetch")

    def test_fork_aliases_also_rename_the_tools(self):
        env = {"FORAGE_TOOL_SEARCH_NAME": "pesquisar", "FORAGE_EXTRACT_TOOL_NAME": "extrair"}
        with mock.patch.dict(os.environ, env):
            config = load_config(str(self.path))
        self.assertEqual(config.tools.search_name, "pesquisar")
        self.assertEqual(config.tools.extract_name, "extrair")

    def test_primary_variable_wins_over_alias(self):
        env = {"FORAGE_SEARCH_NAME": "search", "FORAGE_TOOL_SEARCH_NAME": "ignored"}
        with mock.patch.dict(os.environ, env):
            config = load_config(str(self.path))
        self.assertEqual(config.tools.search_name, "search")

    def test_yaml_section_applies_and_env_still_wins(self):
        self.path.write_text(
            "tools:\n  search_name: da-yaml\n  extract_name: da-yaml\n", encoding="utf-8"
        )
        with mock.patch.dict(os.environ, {"FORAGE_EXTRACT_NAME": "fetch"}):
            config = load_config(str(self.path))
        self.assertEqual(config.tools.search_name, "da-yaml")
        self.assertEqual(config.tools.extract_name, "fetch")

    def test_defaults_when_nothing_is_set(self):
        with mock.patch.dict(os.environ, {}):
            for key in self.TOOL_ENV_KEYS:
                os.environ.pop(key, None)
            config = load_config(str(self.path))
        self.assertEqual(config.tools.search_name, "forage_search")
        self.assertEqual(config.tools.extract_name, "forage_extract")

    def test_blank_name_is_rejected(self):
        with mock.patch.dict(os.environ, {"FORAGE_SEARCH_NAME": "   "}):
            with self.assertRaises(ValueError):
                load_config(str(self.path))


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    unittest.main()
