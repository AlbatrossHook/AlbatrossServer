# Copyright 2025 QingWan (qingwanmail@foxmail.com)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path

from albatross.exceptions import PluginBuildError
from albatross.plugin_builder import (
  BuildOptions,
  BuildResult,
  SUPPORT_CLASS,
  _source_precheck,
  _write_sidecar,
  build_plugin,
  classpath_contains,
  effective_java_version,
  find_gradle_settings,
  gradle_declared_java_versions,
  gradle_module_java_version,
  gradle_module_version,
  manifest_plugin_metadata,
  parse_gradle_project_dependencies,
  parse_gradle_flat_dirs,
  parse_gradle_settings,
  plugin_source_identities,
  resolve_gradle_project_deps,
  resolve_toolchain,
  resource_classpath,
  rewrite_namespace_source,
  uncovered_project_modules,
)

REPO = Path(__file__).resolve().parents[1]
FRAMEWORK_SOURCE = Path(
  os.environ.get('ALBATROSS_TEST_FRAMEWORK_SOURCE')
  or (REPO / 'albatross-java' / 'agent_lib_common' / 'src' / 'main' / 'java')
)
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

BASE_PLUGIN = """
package qing.example;
import qing.albatross.agent.AlbatrossPlugin;
public class BasePlugin extends AlbatrossPlugin {
  public BasePlugin(String libName, String params, int flags) { super(libName, params, flags); }
}
"""

DERIVED_PLUGIN = """
package demo;
import qing.example.BasePlugin;
public class DerivedPlugin extends BasePlugin {
  public DerivedPlugin(String libName, String params, int flags) { super(libName, params, flags); }
}
"""


def _write_executable(path: Path, content: str = '#!/bin/sh\nexit 0\n') -> Path:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(content, encoding='utf-8')
  path.chmod(0o755)
  return path


def make_fake_toolchain(root: Path):
  sdk = root / 'sdk'
  platform = sdk / 'platforms' / 'android-35'
  platform.mkdir(parents=True)
  (platform / 'android.jar').write_bytes(b'')
  d8 = _write_executable(sdk / 'build-tools' / '35.0.0' / 'd8')
  javac = _write_executable(root / 'jdk' / 'bin' / 'javac')
  return sdk, javac, d8


def make_fake_aar(path: Path) -> None:
  classes = io.BytesIO()
  with zipfile.ZipFile(classes, 'w') as archive:
    archive.writestr('demo/Stub.class', b'')
  path.parent.mkdir(parents=True, exist_ok=True)
  with zipfile.ZipFile(path, 'w') as archive:
    archive.writestr('classes.jar', classes.getvalue())


def _aars_only_resource(root: Path) -> Path:
  """Copy the resource AARs without albatross.jar (fallback layout)."""
  resource = root / 'resource'
  jar_dir = resource / 'jar'
  jar_dir.mkdir(parents=True)
  for aar in sorted((RESOURCE_DIR / 'jar').glob('*.aar')):
    shutil.copy2(aar, jar_dir / aar.name)
  return resource


def _real_toolchain_available(tmp: Path) -> bool:
  try:
    resolve_toolchain(BuildOptions(source=str(tmp), cwd=str(tmp)))
    return True
  except Exception:
    return False


def _javac_major(javac: str) -> int | None:
  try:
    proc = subprocess.run([javac, '-version'], capture_output=True, text=True,
                          errors='replace')
  except OSError:
    return None
  match = re.search(r'javac\s+(\d+)', (proc.stderr or '') + (proc.stdout or ''))
  return int(match.group(1)) if match else None


class ToolchainTest(unittest.TestCase):

  def test_fake_sdk_resolution(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      sdk, javac, d8 = make_fake_toolchain(tmp)
      tools = resolve_toolchain(BuildOptions(
        source=str(tmp), cwd=str(tmp), android_sdk=str(sdk), javac=str(javac), d8=str(d8),
      ))
      self.assertEqual(str(javac.resolve()), tools.javac)
      self.assertEqual(str(d8.resolve()), tools.d8)
      self.assertTrue(tools.android_jar.endswith('android-35/android.jar'))

  def test_missing_source_is_an_error(self):
    with tempfile.TemporaryDirectory() as tmp:
      with self.assertRaises(PluginBuildError):
        build_plugin(BuildOptions(source=str(Path(tmp) / 'missing.java'), cwd=tmp))


class ResourceClasspathTest(unittest.TestCase):

  def test_aar_classes_are_extracted_and_support_detection_works(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      resource = tmp / 'resource'
      make_fake_aar(resource / 'jar' / 'annotation-release.aar')
      entries = resource_classpath(str(resource), tmp / 'work')
      self.assertEqual(1, len(entries))
      with zipfile.ZipFile(entries[0]) as archive:
        self.assertIn('demo/Stub.class', archive.namelist())
      self.assertFalse(classpath_contains(entries, SUPPORT_CLASS))

      support_jar = tmp / 'agent.jar'
      with zipfile.ZipFile(support_jar, 'w') as archive:
        archive.writestr(SUPPORT_CLASS, b'')
      self.assertTrue(classpath_contains([str(support_jar)], SUPPORT_CLASS))

  def test_combined_albatross_jar_is_preferred(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      resource = tmp / 'resource'
      jar_dir = resource / 'jar'
      jar_dir.mkdir(parents=True)
      combined = jar_dir / 'albatross.jar'
      with zipfile.ZipFile(combined, 'w') as archive:
        archive.writestr(SUPPORT_CLASS, b'')
      make_fake_aar(jar_dir / 'annotation-release.aar')
      entries = resource_classpath(str(resource), tmp / 'work')
      self.assertEqual([str(combined.resolve())], entries)
      self.assertTrue(classpath_contains(entries, SUPPORT_CLASS))


class DryRunTest(unittest.TestCase):

  def test_java_source_plans_javac_and_d8(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      sdk, javac, d8 = make_fake_toolchain(tmp)
      resource = tmp / 'resource'
      make_fake_aar(resource / 'jar' / 'annotation-release.aar')
      source = tmp / 'src' / 'demo' / 'Foo.java'
      source.parent.mkdir(parents=True)
      source.write_text(PLAIN_JAVA, encoding='utf-8')
      result = build_plugin(BuildOptions(
        source=str(source),
        output=str(tmp / 'out.dex'),
        resource_dir=str(resource),
        android_sdk=str(sdk),
        javac=str(javac),
        d8=str(d8),
        dry_run=True,
        cwd=str(tmp),
      ))
      self.assertTrue(result.dry_run)
      self.assertEqual(2, len(result.commands), result.commands)
      javac_command = result.commands[0]
      d8_command = result.commands[1]
      self.assertNotIn('-bootclasspath', javac_command)
      self.assertIn('-classpath', javac_command)
      self.assertIn('android-35/android.jar', ' '.join(javac_command))
      self.assertIn('annotation-release-classes.jar', ' '.join(javac_command))
      self.assertIn('--min-api', d8_command)
      self.assertIn('26', d8_command)
      idx = d8_command.index('--min-api')
      self.assertEqual('26', d8_command[idx + 1])
      self.assertEqual(str((tmp / 'out.dex').resolve()), result.output)

  def test_dex_source_is_copied_without_tools(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      source = tmp / 'plugin.dex'
      source.write_bytes(b'dex\n035\x00' + b'\x00' * 32)
      result = build_plugin(BuildOptions(
        source=str(source), output=str(tmp / 'copy.dex'), dry_run=True, cwd=str(tmp),
      ))
      self.assertEqual(('copy', str(source.resolve()), str((tmp / 'copy.dex').resolve())),
                       result.commands[0])


@unittest.skipIf(os.name == 'nt', 'the fake toolchain uses POSIX shell scripts')
class SidecarUnicodeTest(unittest.TestCase):

  def test_sidecar_writes_chinese_without_ascii_escapes(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      output = tmp / '插件.dex'
      output.write_bytes(b'dex\n035\x00')
      result = BuildResult(
        output=str(output), source=str(tmp / '中文源码'), classes=1,
        size=output.stat().st_size, dry_run=False, tools={},
        plugin_class='demo.中文插件',
        manifest_metadata={'plugin_name': '中文插件', 'description': '中文描述'},
      )
      sidecar = _write_sidecar(result)
      self.assertIsNotNone(sidecar)
      text = Path(sidecar).read_text(encoding='utf-8')
      self.assertIn('中文插件', text)
      self.assertIn('中文源码', text)
      self.assertNotIn('\\u', text)


class RealCompileTest(unittest.TestCase):

  def test_plain_java_is_compiled_to_dex(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _real_toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = tmp / 'src' / 'demo' / 'Plain.java'
      source.parent.mkdir(parents=True)
      source.write_text(PLAIN_JAVA, encoding='utf-8')
      output = tmp / 'Plain.dex'
      with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        result = build_plugin(BuildOptions(
          source=str(source),
          output=str(output),
          use_resource_jars=False,
          cwd=str(tmp),
        ))
      self.assertTrue(output.is_file())
      self.assertEqual(b'dex\n', output.read_bytes()[:4])
      self.assertGreaterEqual(result.classes, 1)
      self.assertGreater(result.size, 0)

  def test_albatross_plugin_uses_framework_support_without_packaging_it(self):
    marker = FRAMEWORK_SOURCE / 'qing' / 'albatross' / 'agent' / 'AlbatrossPlugin.java'
    aars = sorted((RESOURCE_DIR / 'jar').glob('*.aar'))
    if not marker.is_file() or not aars:
      self.skipTest('framework sources / resource AARs not available')
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _real_toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = tmp / 'src' / 'demo' / 'TinyPlugin.java'
      source.parent.mkdir(parents=True)
      source.write_text(TINY_PLUGIN, encoding='utf-8')
      output = tmp / 'TinyPlugin.dex'
      result = build_plugin(BuildOptions(
        source=str(source),
        output=str(output),
        resource_dir=str(_aars_only_resource(tmp)),
        framework_sources=(str(FRAMEWORK_SOURCE),),
        keep_intermediate=True,
        cwd=str(tmp),
      ))
      try:
        self.assertTrue(output.is_file())
        self.assertEqual(b'dex\n', output.read_bytes()[:4])
        self.assertIn(b'Ldemo/TinyPlugin;', output.read_bytes())
        self.assertTrue(any(str(marker.resolve()) == item for item in result.support_sources),
                        result.support_sources)
        self.assertEqual(1, result.classes)
        # The superclass is referenced (as a type) but must not be defined in the dex.
        self.assertIsNotNone(result.work_dir)
        with zipfile.ZipFile(Path(result.work_dir) / 'plugin.jar') as archive:
          names = set(archive.namelist())
          self.assertIn('demo/TinyPlugin.class', names)
          self.assertNotIn('qing/albatross/agent/AlbatrossPlugin.class', names)
      finally:
        if result.work_dir:
          shutil.rmtree(result.work_dir, ignore_errors=True)

  def test_albatross_plugin_compiles_with_combined_jar_only(self):
    combined = RESOURCE_DIR / 'jar' / 'albatross.jar'
    if not combined.is_file():
      self.skipTest('resource/jar/albatross.jar not available')
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _real_toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = tmp / 'src' / 'demo' / 'TinyPlugin.java'
      source.parent.mkdir(parents=True)
      source.write_text(TINY_PLUGIN, encoding='utf-8')
      output = tmp / 'TinyPlugin.dex'
      result = build_plugin(BuildOptions(
        source=str(source),
        output=str(output),
        resource_dir=str(RESOURCE_DIR),
        cwd=str(REPO),
      ))
      self.assertTrue(output.is_file())
      self.assertEqual(b'dex\n', output.read_bytes()[:4])
      self.assertIn(b'Ldemo/TinyPlugin;', output.read_bytes())
      self.assertEqual(1, result.classes)
      self.assertEqual((), result.support_sources)
      self.assertTrue(any('albatross.jar' in item for item in result.classpath), result.classpath)
      self.assertEqual(('demo.TinyPlugin',), result.plugin_classes)
      self.assertEqual('demo.TinyPlugin', result.plugin_class)
      self.assertEqual('class-scan', result.plugin_class_source)
      self.assertIsNotNone(result.sidecar)
      metadata = json.loads(Path(result.sidecar).read_text(encoding='utf-8'))
      self.assertEqual(['demo.TinyPlugin'], metadata['plugin_classes'])
      self.assertEqual('demo.TinyPlugin', metadata['plugin_class'])
      self.assertEqual('class-scan', metadata['plugin_class_source'])
      self.assertEqual(len(output.read_bytes()), metadata['size'])

  def test_stale_manifest_falls_back_to_detected_class(self):
    combined = RESOURCE_DIR / 'jar' / 'albatross.jar'
    if not combined.is_file():
      self.skipTest('resource/jar/albatross.jar not available')
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _real_toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      module = tmp / 'plugin'
      source = module / 'src' / 'main' / 'java' / 'demo' / 'TinyPlugin.java'
      source.parent.mkdir(parents=True)
      source.write_text(TINY_PLUGIN, encoding='utf-8')
      manifest = module / 'src' / 'main' / 'AndroidManifest.xml'
      manifest.write_text(
        '<manifest><application><meta-data android:name="plugin_class" '
        'android:value="demo.ManifestEntry"/></application></manifest>',
        encoding='utf-8',
      )
      result = build_plugin(BuildOptions(
        source=str(module),
        output=str(tmp / 'plugin.dex'),
        resource_dir=str(RESOURCE_DIR),
        cwd=str(REPO),
      ))
      self.assertEqual(('demo.TinyPlugin',), result.plugin_classes)
      self.assertEqual('demo.ManifestEntry', result.manifest_plugin_class)
      self.assertEqual('demo.TinyPlugin', result.plugin_class)
      self.assertEqual('class-scan', result.plugin_class_source)

  def test_matching_manifest_class_is_used(self):
    combined = RESOURCE_DIR / 'jar' / 'albatross.jar'
    if not combined.is_file():
      self.skipTest('resource/jar/albatross.jar not available')
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _real_toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      module = tmp / 'plugin'
      source = module / 'src' / 'main' / 'java' / 'demo' / 'TinyPlugin.java'
      source.parent.mkdir(parents=True)
      source.write_text(TINY_PLUGIN, encoding='utf-8')
      manifest = module / 'src' / 'main' / 'AndroidManifest.xml'
      manifest.write_text(
        '<manifest><application><meta-data android:name="plugin_class" '
        'android:value="demo.TinyPlugin"/></application></manifest>',
        encoding='utf-8',
      )
      result = build_plugin(BuildOptions(
        source=str(module),
        output=str(tmp / 'plugin.dex'),
        resource_dir=str(RESOURCE_DIR),
        cwd=str(REPO),
      ))
      self.assertEqual('demo.TinyPlugin', result.plugin_class)
      self.assertEqual('manifest', result.plugin_class_source)

  def test_no_metadata_flag_skips_sidecar(self):
    combined = RESOURCE_DIR / 'jar' / 'albatross.jar'
    if not combined.is_file():
      self.skipTest('resource/jar/albatross.jar not available')
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _real_toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = tmp / 'src' / 'demo' / 'TinyPlugin.java'
      source.parent.mkdir(parents=True)
      source.write_text(TINY_PLUGIN, encoding='utf-8')
      output = tmp / 'TinyPlugin.dex'
      result = build_plugin(BuildOptions(
        source=str(source),
        output=str(output),
        resource_dir=str(RESOURCE_DIR),
        cwd=str(REPO),
        write_metadata=False,
      ))
      self.assertIsNone(result.sidecar)
      self.assertFalse(Path(str(output) + '.json').exists())

  def test_require_plugin_class_rejects_plain_java(self):
    combined = RESOURCE_DIR / 'jar' / 'albatross.jar'
    if not combined.is_file():
      self.skipTest('resource/jar/albatross.jar not available')
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _real_toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      source = tmp / 'src' / 'demo' / 'Plain.java'
      source.parent.mkdir(parents=True)
      source.write_text(PLAIN_JAVA, encoding='utf-8')
      with self.assertRaises(PluginBuildError) as ctx:
        build_plugin(BuildOptions(
          source=str(source),
          output=str(tmp / 'Plain.dex'),
          resource_dir=str(RESOURCE_DIR),
          cwd=str(REPO),
          require_plugin_class=True,
        ))
      self.assertIn('no AlbatrossPlugin entry class', str(ctx.exception))

  def test_prebuilt_dex_uses_existing_sidecar(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      source = tmp / 'plugin.dex'
      source.write_bytes(b'dex\n035\x00Ldemo/TinyPlugin;\x00' + b'\x00' * 32)
      Path(str(source) + '.json').write_text(
        json.dumps({'plugin_classes': ['demo.TinyPlugin'], 'plugin_class': 'demo.TinyPlugin'}),
        encoding='utf-8',
      )
      output = tmp / 'copy.dex'
      result = build_plugin(BuildOptions(source=str(source), output=str(output), cwd=str(tmp)))
      self.assertEqual(('demo.TinyPlugin',), result.plugin_classes)
      self.assertEqual('demo.TinyPlugin', result.plugin_class)
      self.assertEqual('sidecar', result.plugin_class_source)
      self.assertTrue(Path(str(output) + '.json').is_file())

  def test_plugin_class_inherited_from_classpath_base(self):
    combined = RESOURCE_DIR / 'jar' / 'albatross.jar'
    if not combined.is_file():
      self.skipTest('resource/jar/albatross.jar not available')
    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      if not _real_toolchain_available(tmp):
        self.skipTest('javac/d8/android.jar not available')
      tools = resolve_toolchain(BuildOptions(source=str(tmp), cwd=str(REPO)))
      base = tmp / 'base' / 'qing' / 'example' / 'BasePlugin.java'
      base.parent.mkdir(parents=True)
      base.write_text(BASE_PLUGIN, encoding='utf-8')
      classes = tmp / 'base-classes'
      classes.mkdir()
      subprocess.run(
        [tools.javac, '-encoding', 'UTF-8', '-source', '8', '-target', '8',
         '-proc:none', '-d', str(classes),
         '-classpath', str(tools.android_jar) + os.pathsep + str(combined), str(base)],
        check=True, capture_output=True, text=True,
      )
      base_jar = tmp / 'base.jar'
      with zipfile.ZipFile(base_jar, 'w') as archive:
        archive.write(classes / 'qing' / 'example' / 'BasePlugin.class',
                      'qing/example/BasePlugin.class')
      plugin = tmp / 'plugin' / 'demo' / 'DerivedPlugin.java'
      plugin.parent.mkdir(parents=True)
      plugin.write_text(DERIVED_PLUGIN, encoding='utf-8')
      result = build_plugin(BuildOptions(
        source=str(tmp / 'plugin'),
        output=str(tmp / 'DerivedPlugin.dex'),
        classpath=(str(base_jar),),
        resource_dir=str(RESOURCE_DIR),
        cwd=str(REPO),
      ))
      self.assertEqual(('demo.DerivedPlugin',), result.plugin_classes)
      self.assertEqual('demo.DerivedPlugin', result.plugin_class)
      self.assertEqual('class-scan', result.plugin_class_source)


KOTLIN_BUILD_DEPS = """
plugins { id("com.android.application") }
dependencies {
    val useSourceModules = gradle.extra.has("albatrossSourceAvailable")
    if (useSourceModules) {
        compileOnly(project(":annotation"))
    } else {
        compileOnly("qing.albatross:annotation-release:1.0@aar")
    }
    implementation(project(":common"))
    api(project(path = ":api"))
    compileOnly(project(":hostapi"))
    runtimeOnly(project(":runtime"))
    debugImplementation(project(":debuglib"))
    testImplementation(project(":testlib"))
    implementation("com.google.code.gson:gson:2.10.1")
    // implementation(project(":commented-out"))
    /* compileOnly(project(":block-commented")) */
}
"""

GROOVY_BUILD_DEPS = """
dependencies {
    implementation project(':common')
    compileOnly project(path: ':hostapi')
    testCompileOnly project(':testonly')
}
"""

SETTINGS_KOTLIN = """
pluginManagement { repositories { google(); mavenCentral() } }
rootProject.name = "Demo"
include(":app", ":plugin")
include(":nested:lib")
include ':groovy'
include ':legacy'
project(":legacy").projectDir = file("custom/legacy-dir")
// include(":commented")
"""

BUNDLED_PLUGIN = """
package demo;
import demo.common.Shared;
import demo.host.HostApi;
public class BundledPlugin implements HostApi {
  @Override public String hello() { return Shared.name(); }
}
"""

SHARED_JAVA = """
package demo.common;
public class Shared {
  public static String name() { return "shared"; }
}
"""

HOST_API_JAVA = """
package demo.host;
public interface HostApi {
  String hello();
}
"""


def _write_gradle_module(root: Path, name: str, dependencies: str = '') -> Path:
  module = root / name
  (module / 'src' / 'main' / 'java').mkdir(parents=True)
  (module / 'build.gradle.kts').write_text(
    'plugins { id("com.android.library") }\n'
    + ('dependencies {\n' + dependencies + '\n}\n' if dependencies else ''),
    encoding='utf-8',
  )
  return module


class GradleDependencyTest(unittest.TestCase):

  def test_kotlin_dsl_dependencies(self):
    deps = {item.project: item.kind for item in
            parse_gradle_project_dependencies(KOTLIN_BUILD_DEPS)}
    self.assertEqual('classpath', deps[':annotation'])
    self.assertEqual('bundled', deps[':common'])
    self.assertEqual('bundled', deps[':api'])
    self.assertEqual('classpath', deps[':hostapi'])
    self.assertEqual('bundled', deps[':runtime'])
    self.assertEqual('bundled', deps[':debuglib'])
    self.assertNotIn(':testlib', deps)
    self.assertNotIn(':commented-out', deps)
    self.assertNotIn(':block-commented', deps)

  def test_groovy_dsl_dependencies(self):
    deps = {item.project: item.kind for item in
            parse_gradle_project_dependencies(GROOVY_BUILD_DEPS)}
    self.assertEqual('bundled', deps[':common'])
    self.assertEqual('classpath', deps[':hostapi'])
    self.assertNotIn(':testonly', deps)

  def test_string_dependencies_are_ignored(self):
    text = 'dependencies { implementation "com.example:lib:1.0" }'
    self.assertEqual((), parse_gradle_project_dependencies(text))

  def test_settings_include_and_project_dir_override(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      mapping = parse_gradle_settings(SETTINGS_KOTLIN, root)
      self.assertEqual((root / 'plugin').resolve(), mapping[':plugin'])
      self.assertEqual((root / 'nested' / 'lib').resolve(), mapping[':nested:lib'])
      self.assertEqual((root / 'groovy').resolve(), mapping[':groovy'])
      self.assertEqual((root / 'custom' / 'legacy-dir').resolve(), mapping[':legacy'])
      self.assertNotIn(':commented', mapping)

  def test_settings_discovered_above_module(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      (root / 'settings.gradle').write_text("include ':plugin'\n", encoding='utf-8')
      module = root / 'plugin'
      (module / 'src' / 'main' / 'java').mkdir(parents=True)
      self.assertEqual((root / 'settings.gradle').resolve(),
                       find_gradle_settings(module / 'src' / 'main' / 'java'))
      self.assertEqual((root / 'plugin').resolve(),
                       parse_gradle_settings("include ':plugin'\n", root)[':plugin'])

  def test_resolve_bundled_and_compile_only(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      (root / 'settings.gradle.kts').write_text(
        'include(":plugin", ":common", ":nested", ":hostapi")\n', encoding='utf-8')
      plugin = _write_gradle_module(root, 'plugin', '\n'.join([
        'implementation(project(":common"))',
        'compileOnly(project(":hostapi"))',
      ]))
      common = _write_gradle_module(root, 'common', 'implementation(project(":nested"))')
      _write_gradle_module(root, 'nested', 'implementation(project(":common"))')
      hostapi = _write_gradle_module(root, 'hostapi', 'implementation(project(":ghost"))')
      deps = resolve_gradle_project_deps(plugin)
      self.assertTrue(deps.enabled)
      self.assertEqual((root / 'settings.gradle.kts').resolve(), Path(deps.settings))
      self.assertEqual(
        [(':common', str(common.resolve())), (':nested', str((root / 'nested').resolve()))],
        list(deps.bundled),
      )
      self.assertEqual([(':hostapi', str(hostapi.resolve()))], list(deps.classpath))
      self.assertEqual((':ghost',), deps.missing)

  def test_disabled_skips_detection(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      (root / 'settings.gradle.kts').write_text('include(":plugin", ":common")\n',
                                                encoding='utf-8')
      plugin = _write_gradle_module(root, 'plugin', 'implementation(project(":common"))')
      _write_gradle_module(root, 'common')
      deps = resolve_gradle_project_deps(plugin, enabled=False)
      self.assertFalse(deps.enabled)
      self.assertEqual((), deps.bundled)

  def test_module_version_from_gradle(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      module = _write_gradle_module(root, 'app')
      build = module / 'build.gradle.kts'
      build.write_text('android {\n  defaultConfig {\n    versionName = "1.03"\n  }\n}\n',
                       encoding='utf-8')
      self.assertEqual('1.03', gradle_module_version(module))
      build.write_text('group = "x"\nversion = "0.9.1"\n', encoding='utf-8')
      self.assertEqual('0.9.1', gradle_module_version(module))
      # A nested `version "x"` (cmake block) is not the project version.
      build.write_text('android {\n  externalNativeBuild {\n    cmake {\n'
                       '      version "3.22.1"\n    }\n  }\n}\n', encoding='utf-8')
      self.assertIsNone(gradle_module_version(module))
      build.write_text('versionName = libs.versions.name.get()\n', encoding='utf-8')
      self.assertIsNone(gradle_module_version(module))
      build.unlink()
      (module / 'build.gradle').write_text(
        'android {\n  defaultConfig {\n    versionName "2.0.0"\n  }\n}\n', encoding='utf-8')
      self.assertEqual('2.0.0', gradle_module_version(module))
      self.assertIsNone(gradle_module_version(root / 'no-such-module'))

  def test_uncovered_modules_are_detected(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      module = _write_gradle_module(root, 'hostapi')
      source = module / 'src' / 'main' / 'java' / 'demo' / 'host' / 'HostApi.java'
      source.parent.mkdir(parents=True)
      source.write_text(HOST_API_JAVA, encoding='utf-8')
      classes = root / 'classes'
      classes.mkdir()
      self.assertEqual([(':hostapi', str(module.resolve()))],
                       uncovered_project_modules([str(classes)], [(':hostapi', str(module))]))
      (classes / 'demo' / 'host').mkdir(parents=True)
      (classes / 'demo' / 'host' / 'HostApi.class').write_bytes(b'\xca\xfe\xba\xbe')
      self.assertEqual([], uncovered_project_modules([str(classes)],
                                                     [(':hostapi', str(module))]))


class GradleJavaVersionTest(unittest.TestCase):
  """Per-module sourceCompatibility drives javac: framework modules are Java 17."""

  def _module(self, root: Path) -> Path:
    (root / 'settings.gradle.kts').write_text('include(":hostapi")\n', encoding='utf-8')
    return _write_gradle_module(root, 'hostapi')

  def test_literal_forms(self):
    with tempfile.TemporaryDirectory() as tmp:
      module = self._module(Path(tmp))
      build = module / 'build.gradle.kts'
      for text, expected in (
        ('android { compileOptions { sourceCompatibility = JavaVersion.VERSION_1_8 } }', 8),
        ('android { compileOptions { sourceCompatibility = JavaVersion.VERSION_17 } }', 17),
        ('android { compileOptions { sourceCompatibility = JavaVersion.toVersion(11) } }', 11),
        ('android { compileOptions { sourceCompatibility = "1.8" } }', 8),
      ):
        with self.subTest(text=text):
          build.write_text(text, encoding='utf-8')
          self.assertEqual(expected, gradle_module_java_version(module))

  def test_groovy_form(self):
    with tempfile.TemporaryDirectory() as tmp:
      module = self._module(Path(tmp))
      (module / 'build.gradle.kts').unlink()
      build = module / 'build.gradle'
      build.write_text('android { compileOptions { sourceCompatibility 1.8 } }', encoding='utf-8')
      self.assertEqual(8, gradle_module_java_version(module))
      build.write_text('android { compileOptions { sourceCompatibility = 17 } }', encoding='utf-8')
      self.assertEqual(17, gradle_module_java_version(module))

  def test_version_catalog_reference(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      module = self._module(root)
      (root / 'gradle').mkdir()
      (root / 'gradle' / 'libs.versions.toml').write_text(
        '[versions]\njavaVersion = "VERSION_17"\ncompileSdk = "36"\n', encoding='utf-8')
      (module / 'build.gradle.kts').write_text(
        'android { compileOptions { sourceCompatibility = '
        'JavaVersion.valueOf(libs.versions.javaVersion.get()) } }', encoding='utf-8')
      self.assertEqual(17, gradle_module_java_version(module))

  def test_undeclared_and_missing_module(self):
    with tempfile.TemporaryDirectory() as tmp:
      module = self._module(Path(tmp))
      self.assertIsNone(gradle_module_java_version(module))
      self.assertIsNone(gradle_module_java_version(Path(tmp) / 'nope'))

  def test_effective_version_takes_the_highest(self):
    self.assertEqual(8, effective_java_version(8, [None, 0]))
    self.assertEqual(17, effective_java_version(8, [None, 17]))
    self.assertEqual(17, effective_java_version(17, [8]))


class GradleFlatDirTest(unittest.TestCase):
  """``flatDir { dirs(...) }`` repositories provide the project's own AARs."""

  def test_variable_pointing_at_root_parent(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp) / 'albatross-java'
      root.mkdir()
      text = (
        'val aarDirectory = File(rootDir.parentFile, "resource/jar")\n'
        'if (aarDirectory.exists()) {\n'
        '    flatDir {\n'
        '        dirs(aarDirectory)\n'
        '    }\n'
        '}\n'
      )
      self.assertEqual((Path(tmp) / 'resource' / 'jar').resolve(),
                       parse_gradle_flat_dirs(text, root)[0])

  def test_literal_and_helper_forms(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      text = (
        'repositories {\n'
        '  flatDir { dirs("libs", file("more-libs")) }\n'
        '  flatDir.dirs(rootProject.file("shared"))\n'
        '}\n'
      )
      self.assertEqual(
        ((root / 'libs').resolve(), (root / 'more-libs').resolve(),
         (root / 'shared').resolve()),
        parse_gradle_flat_dirs(text, root))

  def test_groovy_form(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      self.assertEqual(((root / 'libs').resolve(),),
                       parse_gradle_flat_dirs("flatDir { dirs 'libs' }\n", root))

  def test_resolution_exposes_flat_dirs(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      (root / 'settings.gradle.kts').write_text(
        'include(":plugin", ":hostapi")\n'
        'repositories {\n'
        '  flatDir { dirs("libs") }\n'
        '}\n', encoding='utf-8')
      plugin = _write_gradle_module(root, 'plugin', 'compileOnly(project(":hostapi"))')
      _write_gradle_module(root, 'hostapi')
      deps = resolve_gradle_project_deps(plugin)
      self.assertEqual(((root / 'libs').resolve(),), tuple(Path(p) for p in deps.flat_dirs))
      self.assertEqual([str((root / 'libs').resolve())], deps.to_dict()['flat_dirs'])


MANIFEST_WITH_META = """<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android">
    <application android:label="MyCapture">
        <meta-data
            android:name="albatross_plugin"
            android:value="true" />
        <meta-data
            android:name="plugin_name"
            android:value="MyCapture" />
        <meta-data
            android:name="plugin_class"
            android:value="demo.MyPlugin" />
        <meta-data
            android:name="plugin_description"
            android:value="captures data" />
        <meta-data
            android:name="plugin_author"
            android:value="QingWan" />
        <meta-data
            android:name="plugin_support"
            android:value="com.a,com.b" />
    </application>
</manifest>
"""


class ManifestMetadataTest(unittest.TestCase):

  def test_reads_plugin_meta_data(self):
    with tempfile.TemporaryDirectory() as tmp:
      module = Path(tmp) / 'app'
      main = module / 'src' / 'main'
      main.mkdir(parents=True)
      (main / 'AndroidManifest.xml').write_text(MANIFEST_WITH_META, encoding='utf-8')
      metadata = manifest_plugin_metadata(module)
      self.assertEqual('demo.MyPlugin', metadata['plugin_class'])
      self.assertEqual('MyCapture', metadata['name'])
      self.assertEqual('captures data', metadata['description'])
      self.assertEqual('QingWan', metadata['author'])
      self.assertEqual('com.a,com.b', metadata['support'])

  def test_missing_manifest_yields_nothing(self):
    with tempfile.TemporaryDirectory() as tmp:
      self.assertEqual({}, manifest_plugin_metadata(Path(tmp) / 'module'))

  def test_name_falls_back_to_a_literal_label(self):
    with tempfile.TemporaryDirectory() as tmp:
      module = Path(tmp) / 'app'
      (module / 'src' / 'main').mkdir(parents=True)
      manifest = module / 'src' / 'main' / 'AndroidManifest.xml'
      manifest.write_text('<manifest><application android:label="LabelOnly"/></manifest>',
                          encoding='utf-8')
      self.assertEqual({'name': 'LabelOnly'}, manifest_plugin_metadata(module))
      manifest.write_text('<manifest><application android:label="@string/app_name"/></manifest>',
                          encoding='utf-8')
      self.assertEqual({}, manifest_plugin_metadata(module))

  def test_single_file_source_finds_the_module_manifest(self):
    with tempfile.TemporaryDirectory() as tmp:
      module = Path(tmp) / 'plugin'
      java = module / 'src' / 'main' / 'java' / 'demo' / 'Foo.java'
      java.parent.mkdir(parents=True)
      java.write_text('package demo; public class Foo {}', encoding='utf-8')
      (module / 'src' / 'main' / 'AndroidManifest.xml').write_text(
        '<manifest><application>'
        '<meta-data android:name="plugin_class" android:value="demo.Foo"/>'
        '</application></manifest>', encoding='utf-8')
      self.assertEqual('demo.Foo', manifest_plugin_metadata(java).get('plugin_class'))

  def test_plain_single_file_layout_finds_a_sibling_manifest(self):
    with tempfile.TemporaryDirectory() as tmp:
      module = Path(tmp) / 'plugin'
      java = module / 'demo' / 'Foo.java'
      java.parent.mkdir(parents=True)
      java.write_text('package demo; public class Foo {}', encoding='utf-8')
      (module / 'AndroidManifest.xml').write_text(
        '<manifest><application>'
        '<meta-data android:name="plugin_class" android:value="demo.Foo"/>'
        '</application></manifest>', encoding='utf-8')
      self.assertEqual('demo.Foo', manifest_plugin_metadata(java).get('plugin_class'))


class GradleProjectCompileTest(unittest.TestCase):

  def _fixture(self, root: Path) -> Path:
    (root / 'settings.gradle.kts').write_text(
      'include(":plugin", ":common", ":hostapi")\n', encoding='utf-8')
    plugin = _write_gradle_module(root, 'plugin', '\n'.join([
      'implementation(project(":common"))',
      'compileOnly(project(":hostapi"))',
    ]))
    common = _write_gradle_module(root, 'common')
    hostapi = _write_gradle_module(root, 'hostapi')
    (common / 'src' / 'main' / 'java' / 'demo' / 'common').mkdir(parents=True)
    (common / 'src' / 'main' / 'java' / 'demo' / 'common' / 'Shared.java').write_text(
      SHARED_JAVA, encoding='utf-8')
    (hostapi / 'src' / 'main' / 'java' / 'demo' / 'host').mkdir(parents=True)
    (hostapi / 'src' / 'main' / 'java' / 'demo' / 'host' / 'HostApi.java').write_text(
      HOST_API_JAVA, encoding='utf-8')
    (plugin / 'src' / 'main' / 'java' / 'demo').mkdir(parents=True)
    (plugin / 'src' / 'main' / 'java' / 'demo' / 'BundledPlugin.java').write_text(
      BUNDLED_PLUGIN, encoding='utf-8')
    return plugin

  def test_bundled_dependency_goes_into_dex_and_compile_only_does_not(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      if not _real_toolchain_available(root):
        self.skipTest('javac/d8/android.jar not available')
      plugin = self._fixture(root)
      with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        result = build_plugin(BuildOptions(
          source=str(plugin),
          output=str(root / 'plugin.dex'),
          use_resource_jars=False,
          keep_intermediate=True,
          cwd=str(root),
        ))
      try:
        self.assertEqual(2, result.classes)
        self.assertEqual([':hostapi'], result.gradle_deps['compiled'])
        self.assertEqual([':common'],
                         [item['project'] for item in result.gradle_deps['bundled']])
        with zipfile.ZipFile(Path(result.work_dir) / 'plugin.jar') as archive:
          names = set(archive.namelist())
        self.assertIn('demo/BundledPlugin.class', names)
        self.assertIn('demo/common/Shared.class', names)
        self.assertNotIn('demo/host/HostApi.class', names)
      finally:
        if result.work_dir:
          shutil.rmtree(result.work_dir, ignore_errors=True)

  def test_project_dependency_keeps_its_declared_java_version(self):
    """A Java 17 module (framework code: instanceof patterns) must still compile
    when the plugin module itself declares Java 8 (the default)."""
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      if not _real_toolchain_available(root):
        self.skipTest('javac/d8/android.jar not available')
      tools = resolve_toolchain(BuildOptions(source=str(root), cwd=str(root)))
      if (_javac_major(tools.javac) or 0) < 17:
        self.skipTest('javac too old for Java 17 sources')
      plugin = self._fixture(root)
      hostapi = root / 'hostapi'
      (hostapi / 'build.gradle.kts').write_text(
        'plugins { id("com.android.library") }\n'
        'android { compileOptions { sourceCompatibility = JavaVersion.VERSION_17 } }\n',
        encoding='utf-8')
      (hostapi / 'src' / 'main' / 'java' / 'demo' / 'host' / 'HostApi.java').write_text(
        'package demo.host;\n'
        'public interface HostApi {\n'
        '  String hello();\n'
        '  default String pick(Object value) {\n'
        '    if (value instanceof String text) { return text; }\n'
        '    return "";\n'
        '  }\n'
        '}\n', encoding='utf-8')
      with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        result = build_plugin(BuildOptions(
          source=str(plugin),
          output=str(root / 'plugin.dex'),
          use_resource_jars=False,
          keep_intermediate=True,
          cwd=str(root),
        ))
      try:
        self.assertEqual([':hostapi'], result.gradle_deps['compiled'])
        self.assertEqual(17, result.gradle_deps['java_versions']['classpath'][':hostapi'])
        dep_commands = [command for command in result.commands
                        if command and str(command[-1]).endswith('project-deps.args')]
        self.assertTrue(dep_commands, result.commands)
        self.assertEqual('17', dep_commands[0][dep_commands[0].index('-source') + 1])
      finally:
        if result.work_dir:
          shutil.rmtree(result.work_dir, ignore_errors=True)

  def test_flatdir_repository_artifacts_join_the_classpath(self):
    """The project's own flatDir jars/AARs must precede the bundled albatross.jar.

    AlbatrossServer resolves its framework AARs through flatDir; compiling a
    module from source against a *different* framework revision reports
    "cannot find symbol" (e.g. FieldDef<AppBindData>.appInfo).
    """
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      if not _real_toolchain_available(root):
        self.skipTest('javac/d8/android.jar not available')
      tools = resolve_toolchain(BuildOptions(source=str(root), cwd=str(root)))
      plugin = self._fixture(root)
      (root / 'libs').mkdir()
      ext_source = root / 'ext-src' / 'demo' / 'dep' / 'Ext.java'
      ext_source.parent.mkdir(parents=True)
      ext_source.write_text(
        'package demo.dep;\npublic class Ext {\n'
        '  public static String v() { return "x"; }\n}\n', encoding='utf-8')
      ext_classes = root / 'ext-classes'
      subprocess.run([tools.javac, '-source', '8', '-target', '8', '-d', str(ext_classes),
                      str(ext_source)], check=True, capture_output=True)
      with zipfile.ZipFile(root / 'libs' / 'ext-deps.jar', 'w') as archive:
        for path in ext_classes.rglob('*.class'):
          archive.write(path, path.relative_to(ext_classes).as_posix())
      settings = root / 'settings.gradle.kts'
      settings.write_text(settings.read_text(encoding='utf-8')
                          + 'repositories { flatDir { dirs("libs") } }\n', encoding='utf-8')
      (root / 'hostapi' / 'src' / 'main' / 'java' / 'demo' / 'host' / 'HostApi.java').write_text(
        'package demo.host;\n'
        'public interface HostApi {\n'
        '  String hello();\n'
        '  default String ext() { return demo.dep.Ext.v(); }\n'
        '}\n', encoding='utf-8')
      with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        result = build_plugin(BuildOptions(
          source=str(plugin),
          output=str(root / 'plugin.dex'),
          use_resource_jars=False,
          keep_intermediate=True,
          cwd=str(root),
        ))
      try:
        self.assertEqual([':hostapi'], result.gradle_deps['compiled'])
        self.assertIn(str((root / 'libs').resolve()), result.gradle_deps['flat_dirs'])
        dep_commands = [command for command in result.commands
                        if command and str(command[-1]).endswith('project-deps.args')]
        self.assertTrue(dep_commands, result.commands)
        classpath = dep_commands[0][dep_commands[0].index('-classpath') + 1]
        self.assertIn('ext-deps.jar', classpath)
      finally:
        if result.work_dir:
          shutil.rmtree(result.work_dir, ignore_errors=True)

  def test_gradle_deps_can_be_disabled(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      if not _real_toolchain_available(root):
        self.skipTest('javac/d8/android.jar not available')
      plugin = self._fixture(root)
      with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        with self.assertRaises(PluginBuildError) as caught:
          build_plugin(BuildOptions(
            source=str(plugin),
            output=str(root / 'plugin.dex'),
            use_resource_jars=False,
            use_gradle_deps=False,
            cwd=str(root),
          ))
      self.assertIn('demo.common', str(caught.exception))


class SourcePrecheckTest(unittest.TestCase):
  """Only the compiled tree decides; unit-test sources are not in the dex."""

  def _module(self, root: Path) -> tuple[Path, Path]:
    module = root / 'plugin'
    java = module / 'src' / 'main' / 'java' / 'demo' / 'TinyPlugin.java'
    java.parent.mkdir(parents=True)
    java.write_text(TINY_PLUGIN, encoding='utf-8')
    return module, java

  def test_kotlin_unit_test_does_not_block_java_plugin(self):
    with tempfile.TemporaryDirectory() as tmp:
      module, java = self._module(Path(tmp))
      for relative in ('src/test/kotlin/TinyPluginTest.kt',
                       'src/testDebug/kotlin/TinyPluginTest.kt'):
        path = module / relative
        path.parent.mkdir(parents=True)
        path.write_text('class TinyPluginTest\n', encoding='utf-8')
      aidl = module / 'src' / 'androidTest' / 'aidl' / 'demo' / 'ITest.aidl'
      aidl.parent.mkdir(parents=True)
      aidl.write_text('package demo; interface ITest {}\n', encoding='utf-8')
      _source_precheck(module, [java])  # must not raise

  def test_kotlin_in_main_sources_still_rejected(self):
    with tempfile.TemporaryDirectory() as tmp:
      module, java = self._module(Path(tmp))
      kotlin = module / 'src' / 'main' / 'kotlin' / 'Helper.kt'
      kotlin.parent.mkdir(parents=True)
      kotlin.write_text('class Helper\n', encoding='utf-8')
      with self.assertRaises(PluginBuildError) as caught:
        _source_precheck(module, [java])
      self.assertIn('Kotlin source is not supported', str(caught.exception))

  def test_kotlin_in_variant_source_set_still_rejected(self):
    with tempfile.TemporaryDirectory() as tmp:
      module, java = self._module(Path(tmp))
      kotlin = module / 'src' / 'debug' / 'kotlin' / 'DebugHelper.kt'
      kotlin.parent.mkdir(parents=True)
      kotlin.write_text('class DebugHelper\n', encoding='utf-8')
      with self.assertRaises(PluginBuildError):
        _source_precheck(module, [java])


class NamespaceRewriteTest(unittest.TestCase):
  """插件源码改写只动框架 API 前缀，目标 app 的类名/进程名保持原样。"""

  def test_framework_references_are_rewritten(self):
    from albatross import class_map
    source = (
      'package qing.albatross.plugin.reload;\n'
      'import qing.albatross.agent.AlbatrossPlugin;\n'
      'import qing.albatross.core.Albatross;\n'
      'static final String DESC = "Lqing/albatross/server/UnixRpcInstance;";\n'
      'static final String MIXED = "qing.albatross/core/Albatross";\n'
      'JNIEXPORT void JNICALL Java_qing_albatross_core_Foo_native();\n'
    )
    out = rewrite_namespace_source(source, 'albns.test')
    base_pkg = class_map.map_package('albns.test', 'agent')
    base = class_map.map_relative('albns.test', 'agent/AlbatrossPlugin').rsplit('/', 1)[-1]
    core_pkg = class_map.map_package('albns.test', 'core')
    core = class_map.map_relative('albns.test', 'core/Albatross').rsplit('/', 1)[-1]
    rpc_pkg = class_map.map_package('albns.test', 'server')
    rpc = class_map.map_relative('albns.test', 'server/UnixRpcInstance').rsplit('/', 1)[-1]
    self.assertIn('package albns.test.plugin.reload;', out)
    self.assertIn(f'import albns.test.{base_pkg.replace("/", ".")}.{base};', out)
    self.assertIn(f'import albns.test.{core_pkg.replace("/", ".")}.{core};', out)
    self.assertIn(f'Lalbns/test/{rpc_pkg}/{rpc};', out)
    self.assertIn(f'albns/test/{core_pkg}/{core}', out)
    self.assertIn('Java_albns_test_core_Foo_native', out)
    self.assertNotIn('qing.albatross', out)
    self.assertNotIn('qing/albatross', out)
    self.assertNotIn('qing_albatross', out)

  def test_target_app_names_are_preserved(self):
    source = (
      '@TargetClass(className = "qing.albatross.demo.AlbatrossDemoMainActivity")\n'
      '@TargetClass(className = "qing.albatross.inject_demo.TestClass")\n'
      'static final String ACTION = "qing.albatross.demo.RUN_TEST";\n'
    )
    out = rewrite_namespace_source(source, 'albns.test')
    self.assertIn('qing.albatross.demo.AlbatrossDemoMainActivity', out)
    self.assertIn('qing.albatross.inject_demo.TestClass', out)
    self.assertIn('qing.albatross.demo.RUN_TEST', out)

  def test_wildcard_import_maps_package_and_simple_names(self):
    from albatross import class_map
    source = (
      'import qing.albatross.core.*;\n'
      'class P { Albatross a; }\n'
    )
    out = rewrite_namespace_source(source, 'albns.test')
    core_pkg = class_map.map_package('albns.test', 'core').replace('/', '.')
    core = class_map.map_relative('albns.test', 'core/Albatross').rsplit('/', 1)[-1]
    self.assertIn(f'import albns.test.{core_pkg}.*;', out)
    self.assertIn(f'{core} a;', out)
    self.assertNotIn('Albatross', out)

  def test_static_and_nested_imports_keep_member_and_leaf(self):
    from albatross import class_map
    source = (
      'import static qing.albatross.annotation.ExecutionOption.DEFAULT_OPTION;\n'
      'import qing.albatross.core.Albatross.ActivityThreadH;\n'
      'class P { int x = DEFAULT_OPTION; ActivityThreadH h; }\n'
    )
    out = rewrite_namespace_source(source, 'albns.test')
    albatross = class_map.map_relative(
      'albns.test', 'core/Albatross').rsplit('/', 1)[-1]
    self.assertIn('import static albns.test.', out)
    self.assertIn('.DEFAULT_OPTION;', out)
    self.assertIn(f'{albatross}.ActivityThreadH;', out)
    self.assertIn('DEFAULT_OPTION;', out)
    self.assertIn('ActivityThreadH h;', out)

  def test_simple_name_replacement_skips_literals_and_comments(self):
    from albatross import class_map
    source = (
      'import qing.albatross.core.Albatross;\n'
      '// Albatross comment\n'
      'class P { String s = "Albatross failed"; Albatross a; }\n'
    )
    out = rewrite_namespace_source(source, 'albns.test')
    core = class_map.map_relative('albns.test', 'core/Albatross').rsplit('/', 1)[-1]
    self.assertIn('"Albatross failed"', out)
    self.assertIn('// Albatross comment', out)
    self.assertIn(f'{core} a;', out)

  def test_android_subpackage_simple_name_is_mapped(self):
    from albatross import class_map
    source = (
      'import qing.albatross.android.system_server.SystemServerApi;\n'
      'class P { SystemServerApi a; }\n'
    )
    out = rewrite_namespace_source(source, 'albns.test')
    mapped = class_map.map_relative(
      'albns.test', 'android/system_server/SystemServerApi').rsplit('/', 1)[-1]
    self.assertIn(f'{mapped} a;', out)
    self.assertNotIn('SystemServerApi a;', out)

  def test_own_dotted_package_matches_slash_mapping(self):
    import tempfile
    from pathlib import Path
    from albatross import class_map
    with tempfile.TemporaryDirectory() as tmp:
      path = Path(tmp) / 'DemoPlugin.java'
      path.write_text(
        'package qing.albatross.plugin.reload;\npublic class DemoPlugin {}\n',
        encoding='utf-8')
      package_map, fqcn_map, _ = plugin_source_identities([path], 'albns.test')
    canonical = 'qing.albatross.plugin.reload.DemoPlugin'
    expected = 'albns.test.' + class_map.map_relative(
      'albns.test', 'plugin/reload/DemoPlugin').replace('/', '.')
    self.assertEqual(package_map['qing.albatross.plugin.reload'],
                     'albns.test.' + class_map.map_package(
                       'albns.test', 'plugin/reload').replace('/', '.'))
    self.assertEqual(fqcn_map[canonical], expected)

  def test_canonical_namespace_is_a_noop(self):
    source = 'import qing.albatross.core.Albatross;\n'
    self.assertEqual(rewrite_namespace_source(source, 'qing.albatross'), source)


if __name__ == '__main__':
  unittest.main()
