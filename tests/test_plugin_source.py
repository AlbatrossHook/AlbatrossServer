import dataclasses
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from albatross.exceptions import PluginBuildError
from albatross.plugin_builder import BuildOptions, resolve_toolchain
from albatross.plugin_source import (
  PluginSource,
  PreparedPlugin,
  _prune_cache,
  is_plugin_source,
  prepare_plugin,
  source_fingerprint,
)

REPO = Path(__file__).resolve().parents[1]
RESOURCE_DIR = Path(os.environ.get('ALBATROSS_TEST_RESOURCE') or (REPO / 'resource'))

TINY_PLUGIN = """
package demo;
import qing.albatross.agent.AlbatrossPlugin;
import qing.albatross.server.UnixRpcInstance;
public class TinyPlugin extends AlbatrossPlugin {
  public TinyPlugin(String libName, String params, int flags) { super(libName, params, flags); }
  @Override public boolean load(UnixRpcInstance agent) { return super.load(agent); }
}
"""

PLAIN_JAVA = """
package demo;
public class Plain {
  public static String hi() { return "hi"; }
}
"""


def _plugin_source(name: str) -> str:
  return f"""
package demo;
import qing.albatross.agent.AlbatrossPlugin;
import qing.albatross.server.UnixRpcInstance;
public class {name} extends AlbatrossPlugin {{
  public {name}(String libName, String params, int flags) {{ super(libName, params, flags); }}
  @Override public boolean load(UnixRpcInstance agent) {{ return super.load(agent); }}
}}
"""


def _toolchain_available(tmp: Path) -> bool:
  if not (RESOURCE_DIR / 'jar' / 'albatross.jar').is_file():
    return False
  try:
    resolve_toolchain(BuildOptions(source=str(tmp), cwd=str(tmp)))
    return True
  except Exception:
    return False


def _project(tmp: Path) -> Path:
  source = tmp / 'src'
  java = source / 'demo' / 'TinyPlugin.java'
  java.parent.mkdir(parents=True)
  java.write_text(TINY_PLUGIN, encoding='utf-8')
  return source


def _plain_project(tmp: Path) -> Path:
  source = tmp / 'plain'
  java = source / 'demo' / 'Plain.java'
  java.parent.mkdir(parents=True)
  java.write_text(PLAIN_JAVA, encoding='utf-8')
  return source


class SourceDetectionTest(unittest.TestCase):

  def test_source_paths(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      source = _project(tmp)
      self.assertTrue(is_plugin_source(source))
      self.assertTrue(is_plugin_source(source / 'demo' / 'TinyPlugin.java'))
      self.assertFalse(is_plugin_source(tmp / 'plugin.dex'))
      self.assertFalse(is_plugin_source(None))


class PreparePluginTest(unittest.TestCase):

  def test_dry_run_detects_class_and_commands(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = _project(tmp)
      prepared = prepare_plugin(
        PluginSource(str(source), resource_dir=str(RESOURCE_DIR), cwd=str(REPO)),
        dry_run=True, use_cache=False,
      )
      self.assertEqual('demo.TinyPlugin', prepared.plugin_class)
      self.assertEqual('class-scan', prepared.plugin_class_source)
      self.assertIsNotNone(prepared.build)
      self.assertTrue(any('javac' in command[0] for command in prepared.build.commands))
      self.assertTrue(any('d8' in command[0] for command in prepared.build.commands))
      self.assertFalse(Path(prepared.dex).exists())

  def test_cache_roundtrip_and_invalidation(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = _project(tmp)
      cache = tmp / 'cache'
      spec = PluginSource(str(source), resource_dir=str(RESOURCE_DIR), cwd=str(REPO))
      with mock.patch.dict(os.environ, {'ALBATROSS_PLUGIN_CACHE': str(cache)}):
        first = prepare_plugin(spec)
        self.assertFalse(first.cached)
        self.assertEqual('demo.TinyPlugin', first.plugin_class)
        self.assertTrue(Path(first.dex).is_file())
        self.assertIsNotNone(first.fingerprint)

        second = prepare_plugin(spec)
        self.assertTrue(second.cached)
        self.assertEqual(first.dex, second.dex)
        self.assertEqual(first.plugin_class, second.plugin_class)

        # A source edit invalidates the content fingerprint.
        java = source / 'demo' / 'TinyPlugin.java'
        java.write_text(java.read_text(encoding='utf-8') + '\n// changed\n', encoding='utf-8')
        third = prepare_plugin(spec)
        self.assertFalse(third.cached)
        self.assertNotEqual(first.fingerprint, third.fingerprint)
        self.assertNotEqual(first.dex, third.dex)

        forced = prepare_plugin(spec, rebuild=True)
        self.assertFalse(forced.cached)
        self.assertEqual(third.dex, forced.dex)

  def test_single_java_file_fingerprint_tracks_content(self):
    """A lone .java is a file, not a tree: an edit must invalidate the cache."""
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      java = tmp / 'demo' / 'TinyPlugin.java'
      java.parent.mkdir(parents=True)
      java.write_text(TINY_PLUGIN, encoding='utf-8')
      cache = tmp / 'cache'
      spec = PluginSource(str(java), resource_dir=str(RESOURCE_DIR), cwd=str(REPO))
      with mock.patch.dict(os.environ, {'ALBATROSS_PLUGIN_CACHE': str(cache)}):
        first = prepare_plugin(spec)
        self.assertFalse(first.cached)
        self.assertTrue(Path(first.dex).is_file())

        # Content-addressed: touching the file must NOT trigger a rebuild.
        os.utime(java, None)
        touched = prepare_plugin(spec)
        self.assertTrue(touched.cached)
        self.assertEqual(first.fingerprint, touched.fingerprint)

        # Editing it must.
        java.write_text(TINY_PLUGIN + '\n// v2\n', encoding='utf-8')
        edited = prepare_plugin(spec)
        self.assertFalse(edited.cached)
        self.assertNotEqual(first.fingerprint, edited.fingerprint)
        self.assertNotEqual(first.dex, edited.dex)

  def test_single_file_fingerprint_tracks_the_module_manifest(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      module = tmp / 'plugin'
      java = module / 'src' / 'main' / 'java' / 'demo' / 'Foo.java'
      java.parent.mkdir(parents=True)
      java.write_text('package demo; class Foo {}', encoding='utf-8')
      manifest = module / 'src' / 'main' / 'AndroidManifest.xml'
      manifest.write_text('<manifest><application/></manifest>', encoding='utf-8')
      options = BuildOptions(source=str(java), resource_dir=str(RESOURCE_DIR), cwd=str(REPO))
      first = source_fingerprint(java, options)
      manifest.write_text('<manifest><application android:label="L"/></manifest>',
                          encoding='utf-8')
      self.assertNotEqual(first, source_fingerprint(java, options))

  def test_plugin_class_hint_reuses_the_cached_dex(self):
    """--plugin-class only picks the entry point; the dex bytes are identical."""
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = tmp / 'src' / 'demo'
      source.mkdir(parents=True)
      (source / 'One.java').write_text(_plugin_source('One'), encoding='utf-8')
      (source / 'Two.java').write_text(_plugin_source('Two'), encoding='utf-8')
      cache = tmp / 'cache'
      base = PluginSource(str(source.parent), resource_dir=str(RESOURCE_DIR), cwd=str(REPO))
      with mock.patch.dict(os.environ, {'ALBATROSS_PLUGIN_CACHE': str(cache)}):
        first = prepare_plugin(dataclasses.replace(base, plugin_class='demo.One'))
        self.assertFalse(first.cached)
        self.assertEqual('demo.One', first.plugin_class)

        second = prepare_plugin(dataclasses.replace(base, plugin_class='demo.Two'))
        self.assertTrue(second.cached)
        self.assertEqual('demo.Two', second.plugin_class)
        self.assertEqual('explicit', second.plugin_class_source)
        self.assertEqual(first.dex, second.dex)
        self.assertEqual(first.fingerprint, second.fingerprint)

        with self.assertRaises(PluginBuildError) as caught:
          prepare_plugin(dataclasses.replace(base, plugin_class='demo.Missing'))
        self.assertIn('not in the cached dex', str(caught.exception))

  def test_cache_pruning_keeps_newest_and_spares_fresh_entries(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      cache = tmp / 'cache'
      (cache / 'locks').mkdir(parents=True)
      source = tmp / 'src' / 'demo' / 'P.java'
      source.parent.mkdir(parents=True)
      source.write_text('package demo; class P {}', encoding='utf-8')
      entries = []
      for index in range(3):
        directory = cache / f'{index:064x}'
        directory.mkdir()
        meta = directory / 'cache.json'
        meta.write_text(json.dumps({'schema': 2, 'source': str(source)}), encoding='utf-8')
        stamp = 1_000_000 + index * 60
        os.utime(meta, (stamp, stamp))
        entries.append(directory)
      other = cache / ('f' * 64)
      other.mkdir()
      (other / 'cache.json').write_text(json.dumps({'schema': 2, 'source': '/elsewhere'}),
                                        encoding='utf-8')
      os.utime(other / 'cache.json', (1, 1))

      with mock.patch.dict(os.environ, {'ALBATROSS_PLUGIN_CACHE': str(cache),
                                        'ALBATROSS_PLUGIN_CACHE_KEEP': '2',
                                        'ALBATROSS_PLUGIN_CACHE_MIN_AGE': '0'}):
        _prune_cache(source, entries[-1])
      self.assertFalse(entries[0].exists())       # oldest beyond KEEP
      self.assertTrue(entries[1].exists())        # newest beyond KEEP
      self.assertTrue(entries[2].exists())        # the entry just built
      self.assertTrue(other.exists())             # another source is untouched

      # Fresh entries beyond KEEP are left alone: a concurrent process may be
      # pushing that dex right now.  Only entries older than MIN_AGE go away.
      entries[0].mkdir()
      now = time.time()
      for directory in (entries[0], entries[1]):
        meta = directory / 'cache.json'
        meta.write_text(json.dumps({'schema': 2, 'source': str(source)}), encoding='utf-8')
        os.utime(meta, (now, now))
      with mock.patch.dict(os.environ, {'ALBATROSS_PLUGIN_CACHE': str(cache),
                                        'ALBATROSS_PLUGIN_CACHE_KEEP': '1',
                                        'ALBATROSS_PLUGIN_CACHE_MIN_AGE': '3600'}):
        _prune_cache(source, entries[-1])
      self.assertTrue(entries[0].exists())
      self.assertTrue(entries[1].exists())

  def test_cache_output_copy_and_no_metadata(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = _project(tmp)
      cache = tmp / 'cache'
      output = tmp / 'out' / 'plugin.dex'
      spec = PluginSource(str(source), resource_dir=str(RESOURCE_DIR), cwd=str(REPO))
      with mock.patch.dict(os.environ, {'ALBATROSS_PLUGIN_CACHE': str(cache)}):
        first = prepare_plugin(spec, output=str(output))
        self.assertFalse(first.cached)
        self.assertEqual(str(output.resolve()), first.dex)
        self.assertTrue(output.is_file())
        self.assertTrue(Path(str(output) + '.json').is_file())
        self.assertEqual(str(output.resolve()), first.build.output)

        second = prepare_plugin(spec, output=str(output))
        self.assertTrue(second.cached)
        self.assertEqual(str(output.resolve()), second.dex)
        self.assertTrue(Path(str(output) + '.json').is_file())

        no_meta = PluginSource(str(source), resource_dir=str(RESOURCE_DIR), cwd=str(REPO),
                               write_metadata=False)
        output2 = tmp / 'out' / 'plugin-nometa.dex'
        third = prepare_plugin(no_meta, output=str(output2))
        self.assertFalse(Path(str(output2) + '.json').exists())
        self.assertIsNone(third.build.sidecar)
        self.assertIsNone(third.to_dict()['sidecar'])

  def test_cache_require_plugin_class_is_enforced_on_hit(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = _plain_project(tmp)
      cache = tmp / 'cache'
      with mock.patch.dict(os.environ, {'ALBATROSS_PLUGIN_CACHE': str(cache)}):
        prepare_plugin(PluginSource(str(source), resource_dir=str(RESOURCE_DIR), cwd=str(REPO)))
        strict = PluginSource(str(source), resource_dir=str(RESOURCE_DIR), cwd=str(REPO),
                              require_plugin_class=True)
        with self.assertRaises(PluginBuildError):
          prepare_plugin(strict)

  def test_cache_uses_explicit_toolchain_options(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = _project(tmp)
      cache = tmp / 'cache'
      spec = PluginSource(str(source), resource_dir=str(RESOURCE_DIR), cwd=str(REPO),
                          javac='/bin/false')
      with mock.patch.dict(os.environ, {'ALBATROSS_PLUGIN_CACHE': str(cache)}):
        with self.assertRaises(PluginBuildError):
          prepare_plugin(spec, use_cache=False)

  def test_cache_json_schema_matches_build_result(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = _project(tmp)
      cache = tmp / 'cache'
      spec = PluginSource(str(source), resource_dir=str(RESOURCE_DIR), cwd=str(REPO))
      with mock.patch.dict(os.environ, {'ALBATROSS_PLUGIN_CACHE': str(cache)}):
        prepared = prepare_plugin(spec)
      data = prepared.to_dict()
      for key in ('output', 'plugin_classes', 'manifest_plugin_class', 'classpath',
                  'support_sources', 'dry_run', 'work_dir', 'sidecar', 'cached', 'fingerprint'):
        self.assertIn(key, data)
      self.assertEqual(['demo.TinyPlugin'], data['plugin_classes'])

  def test_corrupted_cache_is_rebuilt(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = _project(tmp)
      cache = tmp / 'cache'
      spec = PluginSource(str(source), resource_dir=str(RESOURCE_DIR), cwd=str(REPO))
      with mock.patch.dict(os.environ, {'ALBATROSS_PLUGIN_CACHE': str(cache)}):
        first = prepare_plugin(spec)
        with open(first.dex, 'wb') as fp:
          fp.write(b'not a dex')
        rebuilt = prepare_plugin(spec)
        self.assertFalse(rebuilt.cached)
        self.assertEqual(b'dex\n', Path(rebuilt.dex).read_bytes()[:4])

  def test_fingerprint_tracks_source_and_options(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = _project(tmp)
      options = BuildOptions(source=str(source), resource_dir=str(RESOURCE_DIR), cwd=str(REPO))
      first = source_fingerprint(source, options)
      self.assertEqual(first, source_fingerprint(source, options))
      java = source / 'demo' / 'TinyPlugin.java'
      java.write_text(java.read_text(encoding='utf-8') + '\n// changed\n', encoding='utf-8')
      second = source_fingerprint(source, options)
      self.assertNotEqual(first, second)
      options.min_api = 28
      self.assertNotEqual(second, source_fingerprint(source, options))

  def test_fingerprint_tracks_gradle_dependencies(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      (tmp / 'settings.gradle.kts').write_text(
        'include(":plugin", ":common")\n', encoding='utf-8')
      plugin = tmp / 'plugin'
      (plugin / 'src' / 'main' / 'java' / 'demo').mkdir(parents=True)
      (plugin / 'build.gradle.kts').write_text(
        'dependencies {\n  implementation(project(":common"))\n}\n', encoding='utf-8')
      common = tmp / 'common'
      (common / 'src' / 'main' / 'java' / 'demo' / 'common').mkdir(parents=True)
      (common / 'src' / 'main' / 'java' / 'demo' / 'common' / 'Shared.java').write_text(
        'package demo.common;\npublic class Shared {}\n', encoding='utf-8')
      (plugin / 'src' / 'main' / 'java' / 'demo' / 'Plugin.java').write_text(
        'package demo;\npublic class Plugin extends demo.common.Shared {}\n', encoding='utf-8')
      options = BuildOptions(source=str(plugin), resource_dir=str(RESOURCE_DIR), cwd=str(REPO))
      first = source_fingerprint(plugin, options)
      self.assertEqual(first, source_fingerprint(plugin, options))
      shared = common / 'src' / 'main' / 'java' / 'demo' / 'common' / 'Shared.java'
      shared.write_text(shared.read_text(encoding='utf-8') + '\n// changed\n', encoding='utf-8')
      second = source_fingerprint(plugin, options)
      self.assertNotEqual(first, second)
      disabled = dataclasses.replace(options, use_gradle_deps=False)
      self.assertNotEqual(second, source_fingerprint(plugin, disabled))

  def test_compile_only_dependency_fingerprint_hashes_only_java_sources(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      (tmp / 'settings.gradle.kts').write_text(
        'include(":plugin", ":hostapi")\n', encoding='utf-8')
      plugin = tmp / 'plugin'
      (plugin / 'src' / 'main' / 'java' / 'demo').mkdir(parents=True)
      (plugin / 'build.gradle.kts').write_text(
        'dependencies {\n  compileOnly(project(":hostapi"))\n}\n', encoding='utf-8')
      (plugin / 'src' / 'main' / 'java' / 'demo' / 'Plugin.java').write_text(
        'package demo;\npublic class Plugin { demo.api.HostApi api; }\n', encoding='utf-8')
      hostapi = tmp / 'hostapi'
      api = hostapi / 'src' / 'main' / 'java' / 'demo' / 'api' / 'HostApi.java'
      api.parent.mkdir(parents=True)
      api.write_text('package demo.api;\npublic class HostApi {}\n', encoding='utf-8')
      options = BuildOptions(source=str(plugin), resource_dir=str(RESOURCE_DIR), cwd=str(tmp))
      first = source_fingerprint(plugin, options)

      # 非编译输入（README / 单测 / 资源）不该触发插件重编。
      (hostapi / 'README.md').write_text('# host api\n', encoding='utf-8')
      (hostapi / 'src' / 'test' / 'java' / 'demo').mkdir(parents=True)
      (hostapi / 'src' / 'test' / 'java' / 'demo' / 'HostApiTest.java').write_text(
        'package demo;\nclass HostApiTest {}\n', encoding='utf-8')
      self.assertEqual(first, source_fingerprint(plugin, options))

      # Java 源是编译输入：常量内联/签名都靠它，变了必须重编。
      api.write_text(api.read_text(encoding='utf-8') + '\n// v2\n', encoding='utf-8')
      second = source_fingerprint(plugin, options)
      self.assertNotEqual(first, second)

      # 新增 main 下的 Kotlin（构建会被 precheck 拒绝）也必须换指纹。
      (hostapi / 'src' / 'main' / 'kotlin').mkdir(parents=True)
      (hostapi / 'src' / 'main' / 'kotlin' / 'Extra.kt').write_text(
        'class Extra\n', encoding='utf-8')
      self.assertNotEqual(second, source_fingerprint(plugin, options))

  def test_plugin_module_unsupported_sources_change_the_fingerprint(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = _project(tmp)
      options = BuildOptions(source=str(source), resource_dir=str(RESOURCE_DIR), cwd=str(tmp))
      first = source_fingerprint(source, options)
      (source / 'demo' / 'Extra.kt').write_text('class Extra\n', encoding='utf-8')
      self.assertNotEqual(first, source_fingerprint(source, options))

  def test_plugin_source_build_options_are_used(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = _project(tmp)
      prepared = prepare_plugin(
        PluginSource(str(source), resource_dir=str(RESOURCE_DIR), cwd=str(REPO),
                     min_api=26, debug=True),
        dry_run=True, use_cache=False,
      )
      d8 = next(command for command in prepared.build.commands if 'd8' in command[0])
      self.assertIn('26', d8)
      self.assertIn('--debug', d8)


class DeviceHelperTest(unittest.TestCase):

  def test_attach_compiles_source_before_push(self):
    from albatross.albatross_client import DexLoadResult
    try:
      from tests.test_attach_diagnostics import make_device
    except ImportError:
      self.skipTest('attach diagnostics fixture not available')
    with tempfile.TemporaryDirectory() as tmp:
      dex = Path(tmp) / 'plugin.dex'
      dex.write_bytes(b'dex\n035\x00Ldemo/TinyPlugin;\x00')
      prepared = PreparedPlugin(
        dex=str(dex), plugin_class='demo.TinyPlugin', source='/tmp/plugin-src',
        plugin_class_source='class-scan',
      )
      dev, client = make_device(pids=[42], inject_result=0,
                                load_result=DexLoadResult.DEX_LOAD_SUCCESS)
      with mock.patch('albatross.device._prepare_plugin_arg',
                      return_value=(prepared.dex, prepared.plugin_class, prepared)):
        result = dev.attach('com.foo', '/tmp/plugin-src')
      self.assertEqual([42], result)
      args = client.load_plugin_args[0]
      self.assertTrue(args[8].endswith('/plugin.dex'), args[8])
      self.assertEqual('demo.TinyPlugin', args[10])

  def test_prepare_plugin_arg_passes_sources_through_builder(self):
    from albatross import device
    with tempfile.TemporaryDirectory() as tmp:
      source = _project(Path(tmp))
      prepared = PreparedPlugin(
        dex=str(Path(tmp) / 'plugin.dex'),
        plugin_class='demo.TinyPlugin',
        source=str(source),
        plugin_class_source='class-scan',
      )
      with mock.patch('albatross.plugin_source.prepare_plugin', return_value=prepared):
        dex, plugin_class, result = device._prepare_plugin_arg(str(source), None)
      self.assertEqual(prepared.dex, dex)
      self.assertEqual('demo.TinyPlugin', plugin_class)
      self.assertIs(result, prepared)

  def test_prepare_plugin_arg_leaves_dex_untouched(self):
    from albatross import device
    dex, plugin_class, prepared = device._prepare_plugin_arg('/tmp/plugin.dex', 'demo.TinyPlugin')
    self.assertEqual('/tmp/plugin.dex', dex)
    self.assertEqual('demo.TinyPlugin', plugin_class)
    self.assertIsNone(prepared)

  def test_source_without_entry_class_is_rejected(self):
    from albatross import device
    with tempfile.TemporaryDirectory() as tmp:
      source = _project(Path(tmp))
      prepared = PreparedPlugin(
        dex=str(Path(tmp) / 'plugin.dex'),
        plugin_class=None,
        source=str(source),
      )
      with mock.patch('albatross.plugin_source.prepare_plugin', return_value=prepared):
        with self.assertRaises(ValueError):
          device._prepare_plugin_arg(str(source), None)


if __name__ == '__main__':
  unittest.main()
