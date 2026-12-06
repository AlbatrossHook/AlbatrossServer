import contextlib
import functools
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

from albatross import plugin_repo, plugin_store
from albatross.exceptions import PluginRepoError
from tests.env_helpers import pythonpath
from tests.payload_helpers import make_payload
from tests.plugin_helpers import fake_dex, fake_sidecar, make_bundle, make_plugin_dir, zip_directory

REPO = Path(__file__).resolve().parents[1]
PACKAGE_PARENT = REPO / 'albatross-python'


class _QuietHandler(http.server.SimpleHTTPRequestHandler):

  def log_message(self, *args):
    pass


@contextlib.contextmanager
def serve(directory):
  handler = functools.partial(_QuietHandler, directory=str(directory))
  server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  try:
    yield f'http://127.0.0.1:{server.server_port}'
  finally:
    server.shutdown()
    server.server_close()


class GitUrlTest(unittest.TestCase):

  def test_looks_like_git_url(self):
    yes = [
      'git+https://github.com/u/p.git',
      'git+ssh://git@github.com/u/p.git',
      'git@github.com:u/p.git',
      'https://github.com/u/p',
      'https://github.com/u/p.git',
      'https://gitlab.com/group/sub/repo',
    ]
    no = [
      'https://github.com/u/p/releases/download/v1/x.zip',
      'https://github.com/u/p/archive/HEAD.zip',
      'https://github.com/u/p/blob/main/README.md',
      'https://raw.githubusercontent.com/u/p/main/x.zip',
      'https://example.com/x.zip',
      'demo-plugin',
    ]
    for value in yes:
      self.assertTrue(plugin_repo.looks_like_git_url(value), value)
    for value in no:
      self.assertFalse(plugin_repo.looks_like_git_url(value), value)

  def test_github_candidates(self):
    self.assertIn('https://github.com/u/p/archive/HEAD.zip',
                  plugin_repo.git_archive_candidates('https://github.com/u/p'))
    ref = plugin_repo.git_archive_candidates('https://github.com/u/p#v1.2.3')
    self.assertIn('https://github.com/u/p/archive/refs/heads/v1.2.3.zip', ref)
    self.assertIn('https://github.com/u/p/archive/refs/tags/v1.2.3.zip', ref)
    ssh = plugin_repo.git_archive_candidates('git@github.com:u/p.git')
    self.assertTrue(ssh[0].startswith('https://github.com/u/p/archive/'))

  def test_gitlab_and_generic_candidates(self):
    gitlab = plugin_repo.git_archive_candidates('https://gitlab.com/g/sub/p')
    self.assertIn('https://gitlab.com/g/sub/p/-/archive/HEAD/p-HEAD.zip', gitlab)
    generic = plugin_repo.git_archive_candidates('git+http://127.0.0.1:9/u/p')
    self.assertIn('http://127.0.0.1:9/u/p/archive/HEAD.zip', generic)


class SourceInstallTest(unittest.TestCase):

  def setUp(self):
    self._temp = tempfile.TemporaryDirectory()
    self.addCleanup(self._temp.cleanup)
    self.tmp = Path(self._temp.name)
    self.store = self.tmp / 'store'

  def _toolchain_available(self) -> bool:
    from albatross.plugin_builder import BuildOptions, resolve_toolchain
    try:
      resolve_toolchain(BuildOptions(source=str(self.tmp), cwd=str(self.tmp)))
      return True
    except Exception:
      return False

  def test_install_from_dex_artifact(self):
    dex = fake_dex(self.tmp / 'art' / 'my-plugin.dex', class_name='demo.ArtPlugin')
    fake_sidecar(dex, class_name='demo.ArtPlugin')
    installed = plugin_repo.install_from_local(dex, root=self.store)
    self.assertEqual('my-plugin', installed.name)
    self.assertEqual('1.0.0', installed.version)
    self.assertEqual('demo.ArtPlugin', installed.plugin_class)
    self.assertEqual('artifact', installed.repo)
    self.assertTrue(Path(installed.dex).is_file())
    self.assertTrue(Path(str(installed.dex) + '.json').is_file())

  def test_dex_without_metadata_needs_a_plugin_class(self):
    dex = fake_dex(self.tmp / 'bare.dex')
    with self.assertRaisesRegex(PluginRepoError, 'entry class'):
      plugin_repo.install_from_local(dex, root=self.store)
    installed = plugin_repo.install_from_local(
      dex, plugin_class='demo.Bare', name='bare', root=self.store)
    self.assertEqual('demo.Bare', installed.plugin_class)

  def _java_module(self, name: str = 'module') -> Path:
    source = self.tmp / name
    java = source / 'src' / 'main' / 'java' / 'demo' / 'Hello.java'
    java.parent.mkdir(parents=True)
    java.write_text('package demo;\npublic class Hello {\n'
                    '  public static String hi() { return "hi"; }\n}\n', encoding='utf-8')
    return source

  def _install_module(self, source: Path, **kwargs):
    from albatross.plugin_builder import BuildOptions
    options = BuildOptions(source=str(source), use_resource_jars=False, cwd=str(self.tmp))
    return plugin_repo.install_from_local(
      source, build_options=options, root=self.store, **kwargs)

  def test_install_from_java_source_directory(self):
    if not self._toolchain_available():
      self.skipTest('javac/d8/android.jar not available')
    source = self._java_module()
    installed = self._install_module(source, name='src-build', version='2.0.0',
                                     plugin_class='demo.Hello')
    self.assertEqual('src-build', installed.name)
    self.assertEqual('2.0.0', installed.version)
    self.assertEqual('demo.Hello', installed.plugin_class)
    self.assertEqual('dir', installed.repo)
    self.assertEqual(b'dex\n', Path(installed.dex).read_bytes()[:4])
    self.assertEqual('src-build', plugin_store.resolve('src-build', root=self.store).name)

  def test_manifest_metadata_fills_description_and_author(self):
    if not self._toolchain_available():
      self.skipTest('javac/d8/android.jar not available')
    source = self._java_module('described')
    manifest = source / 'src' / 'main' / 'AndroidManifest.xml'
    manifest.write_text(
      '<?xml version="1.0" encoding="utf-8"?>\n'
      '<manifest xmlns:android="http://schemas.android.com/apk/res/android">\n'
      '  <application android:label="Described">\n'
      '    <meta-data android:name="plugin_description" android:value="captures data" />\n'
      '    <meta-data android:name="plugin_author" android:value="QingWan" />\n'
      '    <meta-data android:name="plugin_support" android:value="com.allowed" />\n'
      '  </application>\n'
      '</manifest>\n', encoding='utf-8')
    installed = self._install_module(source, name='described', plugin_class='demo.Hello')
    self.assertEqual('captures data', installed.description)
    self.assertEqual('QingWan', installed.author)
    self.assertEqual('com.allowed', installed.support)
    # The installed sidecar keeps the manifest metadata for later dex installs.
    again = plugin_repo.install_from_local(
      Path(installed.dex), name='described-dex', version='2.0.0', root=self.store)
    self.assertEqual('captures data', again.description)
    self.assertEqual('QingWan', again.author)
    # Explicit values win over the manifest.
    overridden = self._install_module(source, name='described', plugin_class='demo.Hello',
                                      version='1.1.0', description='custom')
    self.assertEqual('custom', overridden.description)
    self.assertEqual('QingWan', overridden.author)

  def test_source_install_uses_the_gradle_version(self):
    if not self._toolchain_available():
      self.skipTest('javac/d8/android.jar not available')
    source = self._java_module('versioned')
    (source / 'build.gradle.kts').write_text(
      'android {\n  defaultConfig {\n    versionName = "1.03"\n  }\n}\n', encoding='utf-8')
    installed = self._install_module(source, name='ver-plugin', plugin_class='demo.Hello')
    self.assertEqual('1.03', installed.version)
    explicit = self._install_module(source, name='ver-plugin', plugin_class='demo.Hello',
                                    version='9.9.9')
    self.assertEqual('9.9.9', explicit.version)

  def test_directory_without_manifest_or_sources_is_rejected(self):
    empty = self.tmp / 'empty'
    empty.mkdir()
    with self.assertRaisesRegex(PluginRepoError, 'neither plugin.json nor Java sources'):
      plugin_repo.install_from_local(empty, root=self.store)

  def test_name_and_version_do_not_override_plugin_json(self):
    directory = make_plugin_dir(self.tmp / 'src', name='manifest-plugin')
    with self.assertRaisesRegex(PluginRepoError, 'plugin.json already declares'):
      plugin_repo.install_from_local(directory, name='other', root=self.store)

  def test_default_plugin_name_is_sanitized(self):
    self.assertEqual('my-plugin', plugin_repo.default_plugin_name(self.tmp / 'my plugin'))
    self.assertEqual('plugin', plugin_repo.default_plugin_name(self.tmp / '...'))
    self.assertEqual('deepseek', plugin_repo.default_plugin_name(self.tmp / 'deepseek.dex'))

  def test_install_from_plugin_directory(self):
    directory = make_plugin_dir(self.tmp / 'src', name='src-plugin', version='1.2.0')
    installed = plugin_repo.install_from_plugin_dir(directory, origin='dir', root=self.store)
    self.assertEqual('src-plugin', installed.name)
    self.assertEqual('1.2.0', installed.version)
    self.assertEqual('dir', installed.repo)
    self.assertTrue(Path(installed.dex).is_file())
    resolved = plugin_store.resolve('src-plugin', root=self.store)
    self.assertEqual('demo.SrcPlugin', resolved.plugin_class)

  def test_directory_checksum_mismatch_is_rejected(self):
    directory = make_plugin_dir(self.tmp / 'src', name='bad-plugin')
    with open(directory / 'plugin.dex', 'ab') as handle:
      handle.write(b'changed')
    with self.assertRaisesRegex(PluginRepoError, 'size/sha256'):
      plugin_repo.install_from_plugin_dir(directory, origin='dir', root=self.store)

  def test_install_from_prefixed_archive(self):
    directory = make_plugin_dir(self.tmp / 'src', name='archive-plugin')
    archive = zip_directory(directory, self.tmp / 'repo.zip', prefix='repo-main')
    installed = plugin_repo.install_from_archive(archive, origin='archive', root=self.store)
    self.assertEqual('archive-plugin', installed.name)
    self.assertEqual('archive', installed.repo)

  def test_install_from_archive_with_bundle(self):
    dex = fake_dex(self.tmp / 'bundle.dex')
    fake_sidecar(dex)
    bundle, _ = make_bundle(self.tmp / 'bundle.zip', dex, name='bundled-plugin')
    archive = self.tmp / 'repo.zip'
    with zipfile.ZipFile(archive, 'w') as handle:
      handle.write(bundle, 'repo-main/dist/bundled-plugin.zip')
    installed = plugin_repo.install_from_archive(archive, origin='archive', root=self.store)
    self.assertEqual('bundled-plugin', installed.name)
    self.assertEqual('archive', installed.repo)

  def test_ambiguous_archive_requires_path(self):
    first = make_plugin_dir(self.tmp / 'a', name='plugin-a')
    second = make_plugin_dir(self.tmp / 'b', name='plugin-b')
    archive = self.tmp / 'repo.zip'
    with zipfile.ZipFile(archive, 'w') as handle:
      for directory in (first, second):
        for path in directory.rglob('*'):
          if path.is_file():
            handle.write(path, f'repo-main/{directory.name}/{path.relative_to(directory).as_posix()}')
    with self.assertRaisesRegex(PluginRepoError, 'multiple plugin candidates'):
      plugin_repo.install_from_archive(archive, origin='archive', root=self.store)
    installed = plugin_repo.install_from_archive(
      archive, origin='archive', subpath=first.name, root=self.store)
    self.assertEqual('plugin-a', installed.name)

  def test_unsafe_archive_entry_is_rejected(self):
    archive = self.tmp / 'evil.zip'
    with zipfile.ZipFile(archive, 'w') as handle:
      handle.write(__file__, '../../escape.txt')
    with self.assertRaisesRegex(PluginRepoError, 'unsafe archive entry'):
      plugin_repo.install_from_archive(archive, origin='archive', root=self.store)

  def test_non_plugin_archive_is_rejected(self):
    archive = self.tmp / 'empty.zip'
    with zipfile.ZipFile(archive, 'w') as handle:
      handle.writestr('repo-main/README.md', 'nothing here')
    with self.assertRaisesRegex(PluginRepoError, 'no plugin.json or plugin bundle'):
      plugin_repo.install_from_archive(archive, origin='archive', root=self.store)


class SourceCliTest(unittest.TestCase):

  def setUp(self):
    self._temp = tempfile.TemporaryDirectory()
    self.addCleanup(self._temp.cleanup)
    self.tmp = Path(self._temp.name)
    self.home = self.tmp / 'home'
    self.home.mkdir()
    self.payload = make_payload(self.tmp / 'payload')
    self.config_path = self.tmp / 'albatross_config.toml'
    self.config_path.write_text('lib_name = "libalbatross_base.so"\n', encoding='utf-8')
    self.served = self.tmp / 'served'
    self.served.mkdir()

  def run_cli(self, *args):
    env = {
      'HOME': str(self.home),
      'PATH': os.environ.get('PATH', ''),
      'LANG': os.environ.get('LANG', 'C.UTF-8'),
      'PYTHONPATH': pythonpath(PACKAGE_PARENT),
      'PYTHONIOENCODING': 'utf-8',
      'PYTHONNOUSERSITE': '1',
      'ALBATROSS_CONFIG': str(self.config_path),
      'ALBATROSS_RESOURCE_DIR': str(self.payload),
      'ALBATROSS_PLUGIN_HOME': str(self.tmp / 'plugins'),
      'ALBATROSS_PLUGIN_REPO_CACHE': str(self.tmp / 'repo-cache'),
      'ALBATROSS_PLUGIN_CACHE': str(self.tmp / 'build-cache'),
    }
    return subprocess.run(
      [sys.executable, '-m', 'albatross', *args],
      cwd=str(self.home), env=env, capture_output=True, text=True, timeout=180,
    )

  def test_install_from_directory(self):
    directory = make_plugin_dir(self.tmp / 'src', name='cli-dir')
    proc = self.run_cli('plugin', 'install', str(directory), '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    installed = json.loads(proc.stdout)['plugin']
    self.assertEqual('cli-dir', installed['name'])
    self.assertEqual('dir', installed['repo'])

  def test_path_selects_a_subdirectory(self):
    parent = self.tmp / 'parent'
    directory = make_plugin_dir(parent / 'sub', name='sub-plugin')
    proc = self.run_cli('plugin', 'install', str(parent), '--path',
                        f'sub/{directory.name}', '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    self.assertEqual('sub-plugin', json.loads(proc.stdout)['plugin']['name'])

  def test_missing_path_reports_not_found(self):
    proc = self.run_cli('plugin', 'install', './missing.zip')
    self.assertEqual(2, proc.returncode)
    self.assertIn('plugin path not found', proc.stderr)

  def test_repo_flag_with_url_is_rejected(self):
    proc = self.run_cli('plugin', 'install', 'http://127.0.0.1:1/x.zip', '--repo', 'local')
    self.assertEqual(2, proc.returncode)
    self.assertIn('--repo only applies', proc.stderr)

  def test_install_from_archive_file(self):
    directory = make_plugin_dir(self.tmp / 'src', name='cli-archive')
    archive = zip_directory(directory, self.tmp / 'repo.zip')
    proc = self.run_cli('plugin', 'install', str(archive), '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    self.assertEqual('cli-archive', json.loads(proc.stdout)['plugin']['name'])

  def test_install_from_dex_file(self):
    dex = fake_dex(self.tmp / 'cli.dex', class_name='demo.CliPlugin')
    fake_sidecar(dex, class_name='demo.CliPlugin')
    proc = self.run_cli('plugin', 'install', str(dex), '--name', 'cli-dex',
                        '--version', '3.1.0', '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    installed = json.loads(proc.stdout)['plugin']
    self.assertEqual('cli-dex', installed['name'])
    self.assertEqual('3.1.0', installed['version'])
    self.assertEqual('demo.CliPlugin', installed['plugin_class'])
    self.assertEqual('artifact', installed['repo'])

  def test_name_is_rejected_for_a_manifest_directory(self):
    directory = make_plugin_dir(self.tmp / 'src', name='cli-dir')
    proc = self.run_cli('plugin', 'install', str(directory), '--name', 'other')
    self.assertEqual(2, proc.returncode)
    self.assertIn('plugin.json already declares', proc.stderr)

  def test_empty_directory_is_rejected(self):
    empty = self.tmp / 'empty'
    empty.mkdir()
    proc = self.run_cli('plugin', 'install', str(empty))
    self.assertEqual(2, proc.returncode)
    self.assertIn('neither plugin.json nor Java sources', proc.stderr)

  def test_install_bundle_url_without_zip_suffix(self):
    dex = fake_dex(self.tmp / 'url.dex')
    fake_sidecar(dex)
    bundle, _ = make_bundle(self.tmp / 'url.zip', dex, name='url-plugin')
    (self.served / 'download').write_bytes(bundle.read_bytes())
    with serve(self.served) as base:
      proc = self.run_cli('plugin', 'install', f'{base}/download', '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    self.assertEqual('url-plugin', json.loads(proc.stdout)['plugin']['name'])

  def test_install_archive_url(self):
    directory = make_plugin_dir(self.tmp / 'src', name='url-archive')
    zip_directory(directory, self.served / 'archive.zip')
    with serve(self.served) as base:
      proc = self.run_cli('plugin', 'install', f'{base}/archive.zip', '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    self.assertEqual('url-archive', json.loads(proc.stdout)['plugin']['name'])

  def test_install_git_url_with_ref_and_path(self):
    directory = make_plugin_dir(self.tmp / 'src', name='git-plugin', version='2.0.0')
    zip_directory(directory, self.served / 'u' / 'p' / 'archive' / 'refs' / 'heads' / 'v1.zip',
                  prefix='p-v1/plugins/foo')
    with serve(self.served) as base:
      url = base.replace('http://', 'git+http://') + '/u/p#v1'
      proc = self.run_cli('plugin', 'install', url, '--path', 'plugins/foo', '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    installed = json.loads(proc.stdout)['plugin']
    self.assertEqual('git-plugin', installed['name'])
    self.assertEqual('git', installed['repo'])
    self.assertEqual('2.0.0', installed['version'])


if __name__ == '__main__':
  unittest.main()
