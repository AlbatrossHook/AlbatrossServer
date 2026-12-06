import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from albatross import plugin_bundle
from albatross.exceptions import PluginRepoError
from tests.plugin_helpers import fake_dex, fake_sidecar, make_bundle


class BundleTest(unittest.TestCase):

  def setUp(self):
    self._temp = tempfile.TemporaryDirectory()
    self.addCleanup(self._temp.cleanup)
    self.tmp = Path(self._temp.name)

  def _dex(self, name='tiny.dex', marker=b''):
    dex = fake_dex(self.tmp / name, marker=marker)
    fake_sidecar(dex)
    return dex

  def test_build_is_reproducible(self):
    dex = self._dex()
    first, info = make_bundle(self.tmp / 'one.zip', dex)
    second, info2 = make_bundle(self.tmp / 'two.zip', dex)
    self.assertEqual(info['sha256'], info2['sha256'])
    self.assertEqual(first.read_bytes(), second.read_bytes())

  def test_read_bundle_verifies_artifacts(self):
    dex = self._dex()
    path, info = make_bundle(self.tmp / 'bundle.zip', dex)
    bundle = plugin_bundle.read_bundle(path)
    self.assertEqual('tiny-plugin', bundle.name)
    self.assertEqual('1.0.0', bundle.version)
    self.assertEqual('demo.TinyPlugin', bundle.plugin_class)
    self.assertEqual('plugin.dex', bundle.dex['path'])
    self.assertIsNone(bundle.apk)
    self.assertEqual(info['sha256'], bundle.sha256)

  def test_manifest_requires_dex_or_apk(self):
    manifest = {
      'schema': plugin_bundle.PLUGIN_SCHEMA,
      'name': 'empty',
      'version': '1.0.0',
      'plugin_class': 'demo.Empty',
      'artifacts': {'dex': None, 'apk': None, 'libs': []},
    }
    with self.assertRaisesRegex(PluginRepoError, 'needs plugin.dex or plugin.apk'):
      plugin_bundle.validate_manifest(manifest)

  def test_unsafe_artifact_path_rejected(self):
    manifest = {
      'schema': plugin_bundle.PLUGIN_SCHEMA,
      'name': 'evil',
      'version': '1.0.0',
      'artifacts': {
        'dex': {'path': '../evil.dex', 'sha256': '0' * 64, 'size': 1},
        'apk': None, 'libs': [],
      },
    }
    with self.assertRaisesRegex(PluginRepoError, 'unsafe artifact path'):
      plugin_bundle.validate_manifest(manifest)

  def test_missing_artifact_rejected(self):
    dex = self._dex()
    good, _ = make_bundle(self.tmp / 'good.zip', dex)
    broken = self.tmp / 'broken.zip'
    with zipfile.ZipFile(good) as source, zipfile.ZipFile(broken, 'w') as target:
      for info in source.infolist():
        if info.filename == 'plugin.dex':
          continue
        target.writestr(info, source.read(info.filename))
    with self.assertRaisesRegex(PluginRepoError, 'missing plugin.dex'):
      plugin_bundle.read_bundle(broken)

  def test_tampered_artifact_rejected(self):
    dex = self._dex()
    good, _ = make_bundle(self.tmp / 'good.zip', dex)
    tampered = self.tmp / 'tampered.zip'
    with zipfile.ZipFile(good) as source, zipfile.ZipFile(tampered, 'w') as target:
      for info in source.infolist():
        data = source.read(info.filename)
        if info.filename == 'plugin.dex':
          data = data[:-1] + bytes([data[-1] ^ 0xff])
        target.writestr(info, data)
    with self.assertRaisesRegex(PluginRepoError, 'sha256 mismatch'):
      plugin_bundle.read_bundle(tampered)

  def test_extract_only_writes_declared_entries(self):
    dex = self._dex()
    path, _ = make_bundle(self.tmp / 'bundle.zip', dex)
    with zipfile.ZipFile(path, 'a') as archive:
      archive.writestr('../../escaped.txt', b'pwned')
      archive.writestr('extra.txt', b'ignored')
    destination = self.tmp / 'out'
    plugin_bundle.extract_bundle(path, destination)
    self.assertTrue((destination / 'plugin.dex').is_file())
    self.assertTrue((destination / 'plugin.json').is_file())
    self.assertFalse((destination / 'extra.txt').exists())
    self.assertFalse((self.tmp / 'escaped.txt').exists())
    self.assertEqual(dex.read_bytes(), (destination / 'plugin.dex').read_bytes())

  def test_version_key_orders_like_semver(self):
    ordered = ['1.0.0-alpha', '1.0.0', '1.0.1', '1.10.0', '2.0.0']
    keys = [plugin_bundle.version_key(item) for item in ordered]
    self.assertEqual(keys, sorted(keys))

  def test_version_key_ignores_build_metadata(self):
    self.assertEqual(plugin_bundle.version_key('1.0.0+build'),
                     plugin_bundle.version_key('1.0.0'))
    self.assertLess(plugin_bundle.version_key('1.0.0-alpha'),
                    plugin_bundle.version_key('1.0.0+build'))

  def test_normalize_targets(self):
    self.assertEqual(('a', 'b', 'c'),
                     plugin_bundle.normalize_targets('a,b c'))
    self.assertEqual((), plugin_bundle.normalize_targets(None))


if __name__ == '__main__':
  unittest.main()
