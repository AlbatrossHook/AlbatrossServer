import functools
import http.server
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from albatross import plugin_repo, plugin_store
from albatross.exceptions import PluginRepoError
from tests.plugin_helpers import fake_dex, fake_sidecar


class _QuietHandler(http.server.SimpleHTTPRequestHandler):

  def log_message(self, *args):
    pass


class RepoTest(unittest.TestCase):

  def setUp(self):
    self._temp = tempfile.TemporaryDirectory()
    self.addCleanup(self._temp.cleanup)
    self.tmp = Path(self._temp.name)
    self.repo_dir = self.tmp / 'repo'
    patcher = mock.patch.dict(os.environ, {
      'ALBATROSS_PLUGIN_REPO_CACHE': str(self.tmp / 'cache'),
    })
    patcher.start()
    self.addCleanup(patcher.stop)

  def _tiny_dex(self, marker=b'bundle-url'):
    dex = fake_dex(self.tmp / f'dex-{marker.hex()}.dex', marker=marker)
    fake_sidecar(dex)
    return dex

  def _publish(self, version='1.0.0', marker=b'', repo_dir=None):
    repo_dir = Path(repo_dir or self.repo_dir)
    dex = fake_dex(self.tmp / f'dex-{version}-{marker.hex() or "base"}.dex', marker=marker)
    fake_sidecar(dex)
    return plugin_repo.publish(
      dex=dex, name='tiny-plugin', version=version, repo_dir=repo_dir,
      plugin_class='demo.TinyPlugin', description='tiny plugin', author='tests',
      targets=['com.example.app'])

  def _serve(self, directory):
    handler = functools.partial(_QuietHandler, directory=str(directory))
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    self.addCleanup(server.server_close)
    self.addCleanup(server.shutdown)
    return f'http://127.0.0.1:{server.server_port}/index.json'

  def test_publish_layout_and_index(self):
    result = self._publish()
    bundle = Path(result['bundle'])
    self.assertTrue(bundle.is_file())
    self.assertEqual('plugins/tiny-plugin/1.0.0/tiny-plugin-1.0.0.zip',
                     result['bundle_url'])
    index = json.loads((self.repo_dir / 'index.json').read_text())
    self.assertEqual(plugin_repo.REPO_SCHEMA, index['schema'])
    self.assertEqual('1.0.0', index['plugins'][0]['latest'])
    version = index['plugins'][0]['versions'][0]
    self.assertEqual('demo.TinyPlugin', version['plugin_class'])
    self.assertEqual(['com.example.app'], version['targets'])
    self.assertEqual(result['sha256'], version['bundle']['sha256'])
    self.assertEqual(plugin_repo.sha256_file(bundle), version['bundle']['sha256'])

  def test_publish_new_version_updates_latest(self):
    self._publish('1.0.0')
    self._publish('2.0.0')
    index = json.loads((self.repo_dir / 'index.json').read_text())
    self.assertEqual('2.0.0', index['plugins'][0]['latest'])
    self.assertEqual(['2.0.0', '1.0.0'],
                     [item['version'] for item in index['plugins'][0]['versions']])

  def test_publish_same_version_replaces_bundle(self):
    first = self._publish('1.0.0', marker=b'one')
    second = self._publish('1.0.0', marker=b'two')
    self.assertNotEqual(first['sha256'], second['sha256'])
    index = json.loads((self.repo_dir / 'index.json').read_text())
    versions = index['plugins'][0]['versions']
    self.assertEqual(1, len(versions))
    self.assertEqual(second['sha256'], versions[0]['bundle']['sha256'])

  def test_publish_uses_sidecar_manifest_metadata(self):
    dex = fake_dex(self.tmp / 'meta.dex', class_name='demo.MetaPlugin')
    sidecar = fake_sidecar(dex, class_name='demo.MetaPlugin')
    data = json.loads(sidecar.read_text(encoding='utf-8'))
    data['manifest'] = {'description': 'from manifest', 'author': 'Manifest Author',
                        'support': 'com.allowed'}
    sidecar.write_text(json.dumps(data), encoding='utf-8')
    result = plugin_repo.publish(dex=dex, name='meta-plugin', version='1.0.0',
                                 repo_dir=self.repo_dir)
    installed = plugin_store.install_bundle(Path(result['bundle']), root=self.tmp / 'store')
    self.assertEqual('from manifest', installed.description)
    self.assertEqual('Manifest Author', installed.author)
    self.assertEqual('com.allowed', installed.support)

  def test_publish_requires_an_artifact(self):
    with self.assertRaisesRegex(PluginRepoError, 'needs a dex or an apk'):
      plugin_repo.publish(name='tiny-plugin', version='1.0.0', repo_dir=self.repo_dir)

  def test_dry_run_reports_planned_repo_path(self):
    dex = fake_dex(self.tmp / 'dry.dex')
    fake_sidecar(dex)
    result = plugin_repo.publish(
      dex=dex, name='dry-plugin', version='1.0.0', repo_dir=self.repo_dir,
      plugin_class='demo.TinyPlugin', dry_run=True)
    planned = Path(result['bundle'])
    self.assertEqual(self.repo_dir / 'plugins/dry-plugin/1.0.0/dry-plugin-1.0.0.zip',
                     planned)
    self.assertFalse(planned.exists())
    self.assertFalse((self.repo_dir / 'index.json').exists())

  def test_local_fetch_and_cache(self):
    self._publish()
    repo = plugin_repo.Repository('local', str(self.repo_dir))
    first = plugin_repo.fetch_index(repo)
    self.assertFalse(first.from_cache)
    self.assertEqual(1, len(first.data['plugins']))
    second = plugin_repo.fetch_index(repo)
    self.assertTrue(second.from_cache)
    offline = plugin_repo.fetch_index(repo, offline=True)
    self.assertTrue(offline.from_cache)

  def test_offline_without_cache_raises(self):
    repo = plugin_repo.Repository('empty', str(self.tmp / 'missing'))
    with self.assertRaisesRegex(PluginRepoError, 'no cached index|cannot read index'):
      plugin_repo.fetch_index(repo, offline=True)

  def test_http_fetch_and_download(self):
    published = self._publish()
    url = self._serve(self.repo_dir)
    repo = plugin_repo.Repository('http', url)
    entries = plugin_repo.catalog([repo])
    entry = plugin_repo.find_entry('tiny-plugin', entries=entries)
    self.assertEqual('1.0.0', entry.version)
    path = plugin_repo.download_bundle(entry, self.tmp / 'download')
    self.assertEqual(published['sha256'], plugin_repo.sha256_file(path))
    self.assertEqual(Path(published['bundle']).read_bytes(), Path(path).read_bytes())

  def test_publish_with_external_bundle_url_keeps_the_repo_index_only(self):
    upload = self.tmp / 'upload' / 'tiny-plugin-1.0.0.zip'
    result = plugin_repo.publish(
      dex=self._tiny_dex(), name='tiny-plugin', version='1.0.0', repo_dir=self.repo_dir,
      plugin_class='demo.TinyPlugin', bundle_url='https://cdn.example.com/tiny.zip',
      bundle_out=upload)
    self.assertEqual('https://cdn.example.com/tiny.zip', result['bundle_url'])
    self.assertTrue(upload.is_file())
    self.assertEqual(upload, Path(result['bundle']))
    self.assertFalse((self.repo_dir / 'plugins').exists())
    index = json.loads((self.repo_dir / 'index.json').read_text())
    version = index['plugins'][0]['versions'][0]
    self.assertEqual('https://cdn.example.com/tiny.zip', version['bundle']['url'])
    self.assertEqual(result['sha256'], version['bundle']['sha256'])
    self.assertEqual(upload.stat().st_size, version['bundle']['size'])
    # The catalog entry resolves to the external URL untouched.
    entry = plugin_repo.find_entry('tiny-plugin', entries=plugin_repo.catalog(
      [plugin_repo.Repository('local', str(self.repo_dir))]))
    self.assertEqual('https://cdn.example.com/tiny.zip', entry.bundle_location())

  def test_external_bundle_url_downloads_and_verifies(self):
    upload = self.tmp / 'upload'
    upload.mkdir()
    target = upload / 'tiny-plugin-1.0.0.zip'
    published = plugin_repo.publish(
      dex=self._tiny_dex(), name='tiny-plugin', version='1.0.0', repo_dir=self.repo_dir,
      plugin_class='demo.TinyPlugin', bundle_url=target.as_uri(), bundle_out=target)
    repo = plugin_repo.Repository('local', str(self.repo_dir))
    entry = plugin_repo.find_entry('tiny-plugin', entries=plugin_repo.catalog([repo], refresh=True))
    self.assertEqual(target.as_uri(), entry.bundle_location())
    path = plugin_repo.download_bundle(entry, self.tmp / 'download-file')
    self.assertEqual(published['sha256'], plugin_repo.sha256_file(path))
    # An http-hosted bundle behind a local index goes through the same path.
    index_path = self.repo_dir / 'index.json'
    index = json.loads(index_path.read_text())
    base = self._serve(upload).rsplit('/index.json', 1)[0]
    index['plugins'][0]['versions'][0]['bundle']['url'] = \
      f'{base}/tiny-plugin-1.0.0.zip'
    index_path.write_text(json.dumps(index))
    entry = plugin_repo.find_entry('tiny-plugin', entries=plugin_repo.catalog([repo], refresh=True))
    path = plugin_repo.download_bundle(entry, self.tmp / 'download-http')
    self.assertEqual(published['sha256'], plugin_repo.sha256_file(path))

  def test_publish_rejects_a_relative_bundle_url(self):
    with self.assertRaisesRegex(PluginRepoError, 'absolute URL'):
      plugin_repo.publish(dex=self._tiny_dex(), name='tiny-plugin', version='1.0.0',
                          repo_dir=self.repo_dir, bundle_url='plugins/x.zip')

  def test_checksum_mismatch_rejected(self):
    self._publish()
    index_path = self.repo_dir / 'index.json'
    index = json.loads(index_path.read_text())
    index['plugins'][0]['versions'][0]['bundle']['sha256'] = '0' * 64
    index_path.write_text(json.dumps(index))
    repo = plugin_repo.Repository('local', str(self.repo_dir))
    entries = plugin_repo.catalog([repo], refresh=True)
    entry = plugin_repo.find_entry('tiny-plugin', entries=entries)
    with self.assertRaisesRegex(PluginRepoError, 'sha256 mismatch'):
      plugin_repo.download_bundle(entry, self.tmp / 'download')

  def test_conflicting_bundles_require_a_repo(self):
    other = self.tmp / 'other'
    self._publish('1.0.0', marker=b'one')
    self._publish('1.0.0', marker=b'two', repo_dir=other)
    repos = [plugin_repo.Repository('a', str(self.repo_dir)),
             plugin_repo.Repository('b', str(other))]
    entries = plugin_repo.catalog(repos)
    with self.assertRaisesRegex(PluginRepoError, 'different bundles'):
      plugin_repo.find_entry('tiny-plugin', entries=entries)
    chosen = plugin_repo.find_entry('tiny-plugin', repo='b', entries=entries)
    self.assertEqual('b', chosen.repo)

  def test_priority_wins_for_identical_bundles(self):
    other = self.tmp / 'other'
    self._publish('1.0.0')
    self._publish('1.0.0', repo_dir=other)
    repos = [plugin_repo.Repository('low', str(self.repo_dir), priority=0),
             plugin_repo.Repository('high', str(other), priority=10)]
    entry = plugin_repo.find_entry('tiny-plugin', entries=plugin_repo.catalog(repos))
    self.assertEqual('high', entry.repo)

  def test_find_entry_reports_available_versions(self):
    self._publish('1.0.0')
    self._publish('2.0.0')
    repo = plugin_repo.Repository('local', str(self.repo_dir))
    entries = plugin_repo.catalog([repo])
    with self.assertRaisesRegex(PluginRepoError, r'available: 2.0.0, 1.0.0'):
      plugin_repo.find_entry('tiny-plugin', '9.9.9', entries=entries)

  def test_validate_index_rejects_bad_documents(self):
    with self.assertRaisesRegex(PluginRepoError, 'unsupported schema'):
      plugin_repo.validate_index({'schema': 'nope', 'plugins': []})
    with self.assertRaisesRegex(PluginRepoError, 'no versions'):
      plugin_repo.validate_index({
        'schema': plugin_repo.REPO_SCHEMA,
        'plugins': [{'name': 'tiny', 'versions': []}],
      })

  def test_index_location_variants(self):
    self.assertTrue(plugin_repo.index_location('https://x.test/repo').endswith('/index.json'))
    self.assertTrue(plugin_repo.index_location('https://x.test/repo/index.json')
                    .endswith('/index.json'))
    self.assertTrue(plugin_repo.index_location(str(self.repo_dir)).endswith('index.json'))
    self.assertTrue(plugin_repo.index_location(f'file://{self.repo_dir}')
                    .endswith('index.json'))

  def test_download_url_accepts_local_zip(self):
    published = self._publish()
    path = plugin_repo.download_url(f'file://{published["bundle"]}', self.tmp / 'direct')
    self.assertEqual(published['sha256'], plugin_repo.sha256_file(path))


if __name__ == '__main__':
  unittest.main()
