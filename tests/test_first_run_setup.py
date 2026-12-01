"""Regression tests for first-run CLI configuration, without real credentials/services."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import cli
from src.core import config


class FirstRunSetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'config.yaml'
        self.enterContext(patch.object(config, 'CONFIG_PATH', self.path))
        self.enterContext(patch('sys.stdin.isatty', return_value=True))
        self.enterContext(patch.object(cli, '_is_daemon_running', return_value=True))
        self.enterContext(patch.object(cli, '_init_platform'))
        self.repl = self.enterContext(patch.object(cli, '_run_repl'))
        self.args = cli._build_parser().parse_args(['cli'])

    def test_first_run_saves_model_and_feishu_then_skips_setup(self):
        with patch('builtins.input', side_effect=[
            'test-key', 'https://example.com/v1', 'test-model', 'test-app', ''
        ]), patch.object(config, 'getpass', return_value='test-secret'):
            cli.run_cli(self.args)
        saved = config.load_config()
        self.assertEqual(saved['llm']['name'], 'test-model')
        self.assertEqual(saved['llm']['base_url'], 'https://example.com/v1')
        self.assertEqual(saved['llm']['api_key'], 'test-key')
        self.assertEqual(saved['feishu']['app_secret'], 'test-secret')
        self.assertTrue(config.is_config_complete(saved))
        with patch.object(cli, 'run_setup_wizard') as wizard:
            cli.run_cli(self.args)
            wizard.assert_not_called()
        self.assertEqual(self.repl.call_count, 2)

    def test_cancel_does_not_save_or_start(self):
        with patch('builtins.input', side_effect=KeyboardInterrupt), self.assertRaises(SystemExit) as exc:
            cli.run_cli(self.args)
        self.assertEqual(exc.exception.code, 0)
        self.assertFalse(self.path.exists())
        self.repl.assert_not_called()

    def test_empty_key_does_not_save_or_start(self):
        with patch('builtins.input', return_value=''), self.assertRaises(SystemExit) as exc:
            cli.run_cli(self.args)
        self.assertEqual(exc.exception.code, 1)
        self.assertFalse(self.path.exists())
        self.repl.assert_not_called()
