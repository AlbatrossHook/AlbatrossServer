import json
import tempfile
import unittest
from pathlib import Path

from albatross import plugin_store
from albatross.exceptions import PluginStoreError
from tests.plugin_helpers import fake_dex, fake_sidecar, make_bundle


class StoreTest(unittest.TestCase):

  def setUp(self):
    self._temp = tempfile.TemporaryDirectory()
    self.addCleanup(self._temp.cleanup)
    self.tmp = Path(self._temp.name)
    self.root = self.tmp / 'store'

  def _bundle(self, version='1.0.0', marker=b'', libs=()):
    dex = fake_dex(self.tmp / f'tiny-{version}-{marker.hex() or "base"}.dex', marker=marker)
    fake_sidecar(dex)
    path, _ = make_bundle(self.tmp / f'tiny-{version}-{marker.hex() or "base"}.zip',
                          dex, version=version, libs=libs)
    return path

  def test_install_layout_and_resolve(self):
    path = self._bundle()
    installed = plugin_store.install_bundle(path, repo='local', origin=str(path), root=self.root)
    self.assertEqual('tiny-plugin', installed.name)
    self.assertEqual('1.0.0', installed.version)
    self.assertTrue(Path(installed.dex).is_file())
    self.assertTrue(Path(installed.sidecar).is_file())
    self.assertEqual('demo.TinyPlugin', installed.plugin_class)
    resolved = plugin_store.resolve('tiny-plugin', root=self.root)
    self.assertEqual(installed.root, resolved.root)
    self.assertEqual('local', resolved.repo)

  def test_install_is_idempotent(self):
    path = self._bundle()
    first = plugin_store.install_bundle(path, root=self.root)
    second = plugin_store.install_bundle(path, root=self.root)
    self.assertEqual(first.sha256, second.sha256)
    self.assertEqual(1, len(plugin_store.list_installed(self.root)))

  def test_conflict_requires_force(self):
    first = self._bundle(marker=b'one')
    second = self._bundle(marker=b'two')
    plugin_store.install_bundle(first, root=self.root)
    with self.assertRaisesRegex(PluginStoreError, 'already installed'):
      plugin_store.install_bundle(second, root=self.root)
    replaced = plugin_store.install_bundle(second, root=self.root, force=True)
    self.assertEqual(plugin_store.sha256_file(second), replaced.sha256)

  def test_default_is_highest_version(self):
    plugin_store.install_bundle(self._bundle('1.0.0'), root=self.root)
    plugin_store.install_bundle(self._bundle('2.0.0'), root=self.root)
    self.assertEqual('2.0.0', plugin_store.resolve('tiny-plugin', root=self.root).version)
    self.assertEqual('1.0.0', plugin_store.resolve('tiny-plugin@1.0.0', root=self.root).version)
    plugin_store.uninstall('tiny-plugin', root=self.root)
    self.assertEqual('1.0.0', plugin_store.resolve('tiny-plugin', root=self.root).version)

  def test_uninstall_all(self):
    plugin_store.install_bundle(self._bundle('1.0.0'), root=self.root)
    plugin_store.install_bundle(self._bundle('2.0.0'), root=self.root)
    removed = plugin_store.uninstall('tiny-plugin', all_versions=True, root=self.root)
    self.assertEqual(['2.0.0', '1.0.0'], removed)
    self.assertEqual([], plugin_store.list_installed(self.root))
    with self.assertRaisesRegex(PluginStoreError, 'not installed'):
      plugin_store.resolve('tiny-plugin', root=self.root)

  def test_missing_version_is_usage_error(self):
    plugin_store.install_bundle(self._bundle('1.0.0'), root=self.root)
    with self.assertRaises(PluginStoreError) as raised:
      plugin_store.resolve('tiny-plugin@9.9.9', root=self.root)
    self.assertEqual('plugin_not_found', raised.exception.code)

  def test_scan_rebuilds_a_lost_index(self):
    plugin_store.install_bundle(self._bundle('1.0.0'), root=self.root)
    (self.root / plugin_store.INDEX_NAME).unlink()
    installed = plugin_store.list_installed(self.root)
    self.assertEqual(1, len(installed))
    self.assertEqual('1.0.0', plugin_store.resolve('tiny-plugin', root=self.root).version)

  def test_corrupt_index_is_rebuilt_before_install(self):
    plugin_store.install_bundle(self._bundle('1.0.0'), root=self.root)
    (self.root / plugin_store.INDEX_NAME).write_text('{broken', encoding='utf-8')
    plugin_store.install_bundle(self._bundle('2.0.0'), root=self.root)
    self.assertEqual(2, len(plugin_store.list_installed(self.root)))
    self.assertEqual('2.0.0', plugin_store.resolve('tiny-plugin', root=self.root).version)
    self.assertEqual('1.0.0',
                     plugin_store.resolve('tiny-plugin@1.0.0', root=self.root).version)

  def test_sidecar_output_is_relative(self):
    installed = plugin_store.install_bundle(self._bundle(), root=self.root)
    sidecar = json.loads(Path(installed.sidecar).read_text())
    self.assertEqual('plugin.dex', sidecar['output'])
    self.assertTrue((Path(installed.root) / sidecar['output']).is_file())

  def test_pick_lib_by_abi(self):
    lib = self.tmp / 'arm64-v8a' / 'libtiny.so'
    lib.parent.mkdir(parents=True)
    lib.write_bytes(b'\x7fELF' + b'\x00' * 60)
    path = self._bundle(libs=[('arm64-v8a', lib)])
    installed = plugin_store.install_bundle(path, root=self.root)
    self.assertEqual(str(Path(installed.root) / 'lib/arm64-v8a/libtiny.so'),
                     installed.pick_lib('arm64-v8a'))
    self.assertIsNone(installed.pick_lib('x86_64'))

  def test_looks_like_plugin_ref(self):
    self.assertTrue(plugin_store.looks_like_plugin_ref('tiny-plugin'))
    self.assertTrue(plugin_store.looks_like_plugin_ref('tiny-plugin@1.0.0'))
    self.assertTrue(plugin_store.looks_like_plugin_ref('plugin:tiny-plugin'))
    self.assertFalse(plugin_store.looks_like_plugin_ref('plugin.dex'))
    self.assertFalse(plugin_store.looks_like_plugin_ref('./tiny-plugin'))
    self.assertFalse(plugin_store.looks_like_plugin_ref('/tmp/tiny-plugin'))

  def test_parse_spec_rejects_bad_names(self):
    self.assertEqual(('tiny', None), plugin_store.parse_spec('tiny'))
    self.assertEqual(('tiny', '1.0.0'), plugin_store.parse_spec('tiny@1.0.0'))
    self.assertEqual(('tiny', None), plugin_store.parse_spec('plugin:tiny'))
    with self.assertRaises(PluginStoreError) as raised:
      plugin_store.parse_spec('../evil')
    self.assertEqual('usage', raised.exception.code)

  def test_origin_metadata_round_trips(self):
    path = self._bundle()
    plugin_store.install_bundle(path, repo='official', origin='https://example.test', root=self.root)
    origin = json.loads((self.root / 'tiny-plugin' / '1.0.0' / '.origin.json').read_text())
    self.assertEqual('official', origin['repo'])
    self.assertEqual('https://example.test', origin['origin'])
    self.assertEqual(plugin_store.sha256_file(path), origin['sha256'])


if __name__ == '__main__':
  unittest.main()
