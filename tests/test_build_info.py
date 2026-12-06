import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from albatross import cli
from albatross.build_info import format_build_info, get_build_info

REPO = Path(__file__).resolve().parents[1]


def load_build_info_script():
  path = REPO / 'script' / 'build_info.py'
  spec = importlib.util.spec_from_file_location('_alb_build_info_test', path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


class RuntimeBuildInfoTest(unittest.TestCase):

  def test_source_checkout_has_no_embedded_info(self):
    self.assertEqual({}, get_build_info())

  def test_format(self):
    info = {
      'version': '4.6.6',
      'server': {'commit': '1111111', 'branch': 'master', 'dirty': False},
      'framework': {'commit': '2222222', 'dirty': False},
      'android': {'commit': '3333333', 'dirty': True},
      'payload': {'files': {
        'jniLibs/arm64-v8a/albatross_server': {'size': 1},
        'agent/app_agent.dex': {'size': 1},
        'jar/albatross.jar': {'size': 1},
      }},
      'build': {'built_at': '2026-10-25T00:00:00Z', 'python': '3.10.12'},
    }
    text = format_build_info(info)
    self.assertIn('4.6.6', text)
    self.assertIn('1111111', text)
    self.assertIn('2222222', text)
    self.assertIn('3333333', text)
    self.assertIn('dirty', text)
    self.assertIn('1 ABI', text)

  def test_cli_build_info_json(self):
    sample = {'version': '9.9.9', 'server': {'commit': 'abcdef1'}}
    with mock.patch.object(cli, 'get_build_info', return_value=sample):
      with mock.patch('sys.stdout') as stdout:
        code = cli.main(['build-info', '--json'])
    self.assertEqual(0, code)
    self.assertIn('9.9.9', ''.join(call.args[0] for call in stdout.write.call_args_list))


class BuildInfoHelperTest(unittest.TestCase):

  def setUp(self):
    self.module = load_build_info_script()

  def _git(self, root, *args):
    subprocess.run(['git', '-C', str(root), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                   check=True, capture_output=True, text=True)

  def test_git_info_and_dirty(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      self._git(root, 'init')
      (root / 'a.txt').write_text('a', encoding='utf-8')
      self._git(root, 'add', 'a.txt')
      self._git(root, 'commit', '-m', 'init')
      info = self.module.git_info(root, 'server')
      self.assertEqual('git', info['source'])
      self.assertEqual(12, len(info['commit']))
      self.assertFalse(info['dirty'])
      (root / 'a.txt').write_text('b', encoding='utf-8')
      self.assertTrue(self.module.git_info(root, 'server')['dirty'])

  def test_env_override_without_git(self):
    with tempfile.TemporaryDirectory() as tmp:
      info = self.module.git_info(
        tmp, 'android',
        {'ALBATROSS_ANDROID_COMMIT': 'abc1234', 'ALBATROSS_ANDROID_DIRTY': '1'},
      )
      self.assertEqual('env', info['source'])
      self.assertEqual('abc1234', info['commit'])
      self.assertTrue(info['dirty'])

  def test_payload_manifest_and_verify(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      (root / 'agent').mkdir()
      (root / 'agent' / 'app_agent.dex').write_bytes(b'dex\n035\x00')
      (root / 'jniLibs' / 'arm64-v8a').mkdir(parents=True)
      (root / 'jniLibs' / 'arm64-v8a' / 'albatross_server').write_bytes(b'bin')
      payload = self.module.payload_files(root)
      self.assertIn('agent/app_agent.dex', payload['files'])
      self.assertEqual(2, payload['total_files'])
      manifest = {'payload': payload}
      self.assertEqual([], self.module.verify_payload(root, manifest))
      (root / 'agent' / 'app_agent.dex').write_bytes(b'changed')
      self.assertTrue(self.module.verify_payload(root, manifest))

  def test_local_version(self):
    info = {
      'framework': {'commit': 'a' * 12, 'dirty': False},
      'android': {'commit': 'b' * 12, 'dirty': False},
      'server': {'commit': 'c' * 12, 'dirty': True},
    }
    value = self.module.local_version('4.6.6', info)
    self.assertTrue(value.startswith('4.6.6+alb.'))
    self.assertIn('and.', value)
    self.assertIn('srv.', value)
    self.assertTrue(value.endswith('.dirty'))


if __name__ == '__main__':
  unittest.main()
