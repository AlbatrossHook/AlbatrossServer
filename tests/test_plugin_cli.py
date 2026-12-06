import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.env_helpers import pythonpath
from tests.payload_helpers import make_payload
from tests.plugin_helpers import fake_dex, fake_sidecar

REPO = Path(__file__).resolve().parents[1]
PACKAGE_PARENT = REPO / 'albatross-python'


class PluginCliTest(unittest.TestCase):

  def setUp(self):
    self._temp = tempfile.TemporaryDirectory()
    self.addCleanup(self._temp.cleanup)
    self.tmp = Path(self._temp.name)
    self.home = self.tmp / 'home'
    self.home.mkdir()
    self.payload = make_payload(self.tmp / 'payload')
    self.config_path = self.tmp / 'albatross_config.toml'
    self.config_path.write_text('lib_name = "libalbatross_base.so"\n', encoding='utf-8')
    self.plugin_home = self.tmp / 'plugins'
    self.repo_dir = self.tmp / 'repo'

  def run_cli(self, *args, extra_env=None):
    env = {
      'HOME': str(self.home),
      'PATH': os.environ.get('PATH', ''),
      'LANG': os.environ.get('LANG', 'C.UTF-8'),
      'PYTHONPATH': pythonpath(PACKAGE_PARENT),
      'PYTHONIOENCODING': 'utf-8',
      'PYTHONNOUSERSITE': '1',
      'ALBATROSS_CONFIG': str(self.config_path),
      'ALBATROSS_RESOURCE_DIR': str(self.payload),
      'ALBATROSS_PLUGIN_HOME': str(self.plugin_home),
      'ALBATROSS_PLUGIN_REPO_CACHE': str(self.tmp / 'repo-cache'),
      'ALBATROSS_PLUGIN_CACHE': str(self.tmp / 'build-cache'),
    }
    if extra_env:
      env.update(extra_env)
    return subprocess.run(
      [sys.executable, '-m', 'albatross', *args],
      cwd=str(self.home), env=env, capture_output=True, text=True, timeout=180,
    )

  def _dex(self, marker=b''):
    dex = fake_dex(self.tmp / f'src-{marker.hex() or "base"}.dex', marker=marker)
    fake_sidecar(dex)
    return dex

  def _publish(self, marker=b'', version='1.0.0', *extra):
    dex = self._dex(marker)
    proc = self.run_cli(
      'plugin', 'publish', '--dex', str(dex), '--name', 'tiny-plugin',
      '--version', version, '--repo', str(self.repo_dir),
      '--plugin-class', 'demo.TinyPlugin', '--description', 'tiny',
      '--json', *extra)
    self.assertEqual(0, proc.returncode, proc.stderr)
    return json.loads(proc.stdout)

  def test_publish_install_and_inject_by_name(self):
    published = self._publish()
    self.assertTrue(Path(published['bundle']).is_file())

    proc = self.run_cli('repo', 'add', 'local', str(self.repo_dir), '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)

    proc = self.run_cli('plugin', 'list', '--available', '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    available = json.loads(proc.stdout)['plugins'][0]['available']
    self.assertEqual('1.0.0', available[0]['version'])
    self.assertEqual('local', available[0]['repo'])

    proc = self.run_cli('plugin', 'install', 'tiny-plugin', '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    installed = json.loads(proc.stdout)['plugin']
    self.assertEqual('1.0.0', installed['version'])
    self.assertTrue(Path(installed['dex']).is_file())

    proc = self.run_cli('plugin', 'list', '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    row = json.loads(proc.stdout)['plugins'][0]
    self.assertTrue(row['installed'][0]['default'])

    proc = self.run_cli('inject', 'com.example.app', '--plugin', 'tiny-plugin',
                        '--dry-run', '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    plan = json.loads(proc.stdout)
    self.assertEqual('store', plan['plugin_class_source'])
    self.assertEqual(installed['dex'], plan['plugin'])
    self.assertEqual('demo.TinyPlugin', plan['plugin_class'])
    self.assertEqual('found', plan['class_check'])

  def test_publish_reads_class_from_sidecar(self):
    dex = self._dex()
    proc = self.run_cli(
      'plugin', 'publish', '--dex', str(dex), '--name', 'tiny-plugin',
      '--version', '1.0.0', '--repo', str(self.repo_dir), '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    self.assertEqual('demo.TinyPlugin', json.loads(proc.stdout)['plugin_class'])

  def test_publish_dry_run_does_not_touch_repo(self):
    dex = self._dex()
    proc = self.run_cli(
      'plugin', 'publish', '--dex', str(dex), '--name', 'tiny-plugin',
      '--version', '1.0.0', '--repo', str(self.repo_dir),
      '--plugin-class', 'demo.TinyPlugin', '--dry-run', '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    self.assertTrue(json.loads(proc.stdout)['dry_run'])
    self.assertFalse((self.repo_dir / 'index.json').exists())

  def test_publish_with_bundle_url_keeps_only_the_index(self):
    dex = self._dex()
    upload = self.tmp / 'upload' / 'tiny-plugin-1.0.0.zip'
    proc = self.run_cli(
      'plugin', 'publish', '--dex', str(dex), '--name', 'tiny-plugin',
      '--version', '1.0.0', '--repo', str(self.repo_dir),
      '--bundle-url', 'https://cdn.example.com/tiny-plugin-1.0.0.zip',
      '--bundle-out', str(upload), '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    result = json.loads(proc.stdout)
    self.assertEqual('https://cdn.example.com/tiny-plugin-1.0.0.zip', result['bundle_url'])
    self.assertTrue(upload.is_file())
    self.assertFalse((self.repo_dir / 'plugins').exists())
    index = json.loads((self.repo_dir / 'index.json').read_text())
    self.assertEqual('https://cdn.example.com/tiny-plugin-1.0.0.zip',
                     index['plugins'][0]['versions'][0]['bundle']['url'])

  def test_publish_rejects_source_and_dex_together(self):
    dex = self._dex()
    proc = self.run_cli(
      'plugin', 'publish', str(self.tmp), '--dex', str(dex), '--name', 'tiny-plugin',
      '--version', '1.0.0', '--repo', str(self.repo_dir))
    self.assertEqual(2, proc.returncode)
    self.assertIn('not both', proc.stderr)

  def test_unknown_plugin_is_usage_error(self):
    proc = self.run_cli('plugin', 'install', 'missing-plugin', '--json')
    self.assertEqual(2, proc.returncode)
    self.assertIn('was not found', proc.stdout + proc.stderr)

  def test_install_requires_force_for_changed_bundle(self):
    self._publish(marker=b'one')
    proc = self.run_cli('repo', 'add', 'local', str(self.repo_dir), '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    proc = self.run_cli('plugin', 'install', 'tiny-plugin', '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)

    self._publish(marker=b'two')
    proc = self.run_cli('plugin', 'install', 'tiny-plugin', '--refresh')
    self.assertEqual(1, proc.returncode)
    self.assertIn('already installed', proc.stderr)
    proc = self.run_cli('plugin', 'install', 'tiny-plugin', '--refresh', '--force')
    self.assertEqual(0, proc.returncode, proc.stderr)

  def test_repo_add_list_remove(self):
    proc = self.run_cli('repo', 'add', 'local', str(self.repo_dir), '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    proc = self.run_cli('repo', 'list', '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    repositories = json.loads(proc.stdout)['repositories']
    self.assertEqual('local', repositories[0]['name'])
    self.assertIn('error', repositories[0])

    proc = self.run_cli('repo', 'remove', 'local', '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    proc = self.run_cli('repo', 'list', '--json')
    self.assertEqual([], json.loads(proc.stdout)['repositories'])
    proc = self.run_cli('repo', 'remove', 'local')
    self.assertEqual(1, proc.returncode)


if __name__ == '__main__':
  unittest.main()
