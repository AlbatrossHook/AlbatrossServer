import os
import tempfile
import unittest
from pathlib import Path

from albatross import resources
from tests.payload_helpers import make_payload, write_fake_elf


class FindResourceDirTest(unittest.TestCase):

  def setUp(self):
    self._temp = tempfile.TemporaryDirectory()
    self.addCleanup(self._temp.cleanup)
    self.tmp = Path(self._temp.name)

  def _fake_package_file(self, base: Path) -> Path:
    package_file = base / 'site-packages' / 'albatross' / 'common.py'
    package_file.parent.mkdir(parents=True)
    package_file.write_text('', encoding='utf-8')
    return package_file

  def test_configured_wins_over_env_and_bundled(self):
    package_file = self._fake_package_file(self.tmp)
    configured = self.tmp / 'configured'
    env_dir = self.tmp / 'from-env'
    bundled = package_file.parent / resources.BUNDLED_DIR_NAME
    for path in (configured, env_dir, bundled):
      path.mkdir()
    resolved = resources.find_resource_dir(
      package_file, configured=str(configured), environ={'ALBATROSS_RESOURCE_DIR': str(env_dir)},
    )
    self.assertEqual(str(configured) + os.sep, resolved)

  def test_env_wins_over_bundled(self):
    package_file = self._fake_package_file(self.tmp)
    env_dir = self.tmp / 'from-env'
    env_dir.mkdir()
    (package_file.parent / resources.BUNDLED_DIR_NAME).mkdir()
    resolved = resources.find_resource_dir(
      package_file, configured=str(self.tmp / 'missing'), environ={'ALBATROSS_RESOURCE_DIR': str(env_dir)},
    )
    self.assertEqual(str(env_dir) + os.sep, resolved)

  def test_bundled_payload_is_used_by_installed_packages(self):
    package_file = self._fake_package_file(self.tmp)
    bundled = package_file.parent / resources.BUNDLED_DIR_NAME
    bundled.mkdir()
    resolved = resources.find_resource_dir(package_file, environ={})
    self.assertEqual(str(bundled) + os.sep, resolved)

  def test_source_checkout_resource_is_used_by_developers(self):
    repo = self.tmp / 'repo'
    package_file = repo / 'albatross-python' / 'albatross' / 'common.py'
    package_file.parent.mkdir(parents=True)
    package_file.write_text('', encoding='utf-8')
    source_resource = repo / 'resource'
    source_resource.mkdir()
    resolved = resources.find_resource_dir(package_file, environ={})
    self.assertEqual(str(source_resource) + os.sep, resolved)

  def test_missing_payload_returns_none_and_actionable_message(self):
    package_file = self._fake_package_file(self.tmp)
    self.assertIsNone(resources.find_resource_dir(package_file, environ={}))
    message = resources.missing_resource_message(package_file, environ={})
    self.assertIn('ALBATROSS_RESOURCE_DIR', message)
    self.assertIn('script/build_wheel.py', message)
    self.assertIn(resources.BUNDLED_DIR_NAME, message)


class ValidateResourceDirTest(unittest.TestCase):

  def setUp(self):
    self._temp = tempfile.TemporaryDirectory()
    self.addCleanup(self._temp.cleanup)
    self.root = Path(self._temp.name)

  def test_complete_payload(self):
    make_payload(self.root)
    report = resources.validate_resource_dir(self.root)
    self.assertTrue(report.ok, report.summary())
    self.assertEqual(resources.ABI_ORDER, report.abis)
    self.assertEqual((), report.missing)
    self.assertEqual((), report.invalid)
    self.assertEqual((), report.optional_missing)

  def test_missing_abi_and_agent_are_reported(self):
    make_payload(self.root, abis=('arm64-v8a',), agent=False)
    report = resources.validate_resource_dir(self.root)
    self.assertFalse(report.ok)
    self.assertIn('jniLibs/x86/albatross_server', report.missing)
    self.assertIn('jniLibs/x86/libalbatross_base.so', report.missing)
    self.assertIn('agent/app_agent.dex', report.missing)
    self.assertIn('agent/system_server.dex', report.missing)

  def test_single_abi_payload_can_be_accepted(self):
    make_payload(self.root, abis=('arm64-v8a',))
    report = resources.validate_resource_dir(self.root, require_all_abis=False)
    self.assertTrue(report.ok, report.summary())
    self.assertEqual(('arm64-v8a',), report.abis)

  def test_wrong_elf_machine_is_invalid(self):
    make_payload(self.root)
    write_fake_elf(self.root / 'jniLibs' / 'arm64-v8a' / 'libalbatross_base.so', 'arm64-v8a', machine=62)
    report = resources.validate_resource_dir(self.root)
    self.assertFalse(report.ok)
    joined = ' | '.join(report.invalid)
    self.assertIn('jniLibs/arm64-v8a/libalbatross_base.so', joined)
    self.assertIn('expected ELF64/e_machine=183', joined)

  def test_wrong_elf_class_is_invalid(self):
    make_payload(self.root)
    write_fake_elf(self.root / 'jniLibs' / 'x86' / 'albatross_server', 'x86', elf_class=2)
    report = resources.validate_resource_dir(self.root)
    self.assertFalse(report.ok)
    self.assertTrue(any('ELF64' in item and 'x86' in item for item in report.invalid), report.invalid)

  def test_non_elf_binary_is_invalid(self):
    make_payload(self.root)
    (self.root / 'jniLibs' / 'x86_64' / 'albatross_server').write_bytes(b'not an elf')
    report = resources.validate_resource_dir(self.root)
    self.assertFalse(report.ok)
    self.assertTrue(any('not an ELF' in item for item in report.invalid), report.invalid)

  def test_bad_dex_magic_is_invalid(self):
    make_payload(self.root)
    (self.root / 'agent' / 'app_agent.dex').write_bytes(b'not a dex')
    report = resources.validate_resource_dir(self.root)
    self.assertFalse(report.ok)
    self.assertTrue(any('agent/app_agent.dex' in item for item in report.invalid), report.invalid)

  def test_zip_agent_files_are_accepted(self):
    # The client also loads APK/JAR agents for memory dex.
    make_payload(self.root)
    for name in resources.AGENT_FILES:
      (self.root / 'agent' / name).write_bytes(b'PK\x03\x04' + b'\x00' * 64)
    report = resources.validate_resource_dir(self.root)
    self.assertTrue(report.ok, report.summary())

  def test_missing_optional_entries_are_only_warnings(self):
    make_payload(self.root, plugin=False, jars=False)
    report = resources.validate_resource_dir(self.root)
    self.assertTrue(report.ok, report.summary())
    self.assertIn(resources.DEMO_PLUGIN, report.optional_missing)
    self.assertIn('jar/*.aar', report.optional_missing)

  def test_not_a_directory(self):
    report = resources.validate_resource_dir(self.root / 'missing')
    self.assertFalse(report.ok)
    self.assertIn('not a directory', report.missing[0])

  def test_report_serializes_to_json_compatible_dict(self):
    make_payload(self.root)
    data = resources.validate_resource_dir(self.root).to_dict()
    self.assertTrue(data['ok'])
    self.assertEqual(list(resources.ABI_ORDER), data['abis'])
    self.assertIsInstance(data['missing'], list)


class PayloadFilesTest(unittest.TestCase):

  def test_only_runtime_payload_is_listed(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      make_payload(root)
      (root / 'agent' / '从release下载最新的dex,或自己编译').write_text('placeholder', encoding='utf-8')
      (root / 'notes.txt').write_text('ignore me', encoding='utf-8')
      files = [path.as_posix() for path in resources.iter_payload_files(root)]
      for abi in resources.ABI_ORDER:
        for name in resources.ABI_FILES:
          self.assertIn(f'jniLibs/{abi}/{name}', files)
      for name in resources.AGENT_FILES:
        self.assertIn(f'agent/{name}', files)
      self.assertIn(resources.DEMO_PLUGIN, files)
      self.assertIn('jar/demo-release.aar', files)
      self.assertIn('jar/agent-classes.jar', files)
      self.assertNotIn('notes.txt', files)
      self.assertFalse(any('从release' in path for path in files))

  def test_namespace_manifest_is_shipped(self):
    """发布构建的 namespace.json 要进 wheel（客户端默认类名从这里派生）。"""
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      make_payload(root)
      self.assertNotIn('namespace.json',
                       [path.as_posix() for path in resources.iter_payload_files(root)])
      (root / 'namespace.json').write_text('{"namespace": "albns.test"}', encoding='utf-8')
      self.assertIn('namespace.json',
                    [path.as_posix() for path in resources.iter_payload_files(root)])

  def test_combined_jar_replaces_aars(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      make_payload(root)
      (root / 'jar' / 'albatross.jar').write_bytes(b'PK\x03\x04' + b'\x00' * 64)
      files = [path.as_posix() for path in resources.iter_payload_files(root)]
      self.assertIn('jar/albatross.jar', files)
      self.assertNotIn('jar/demo-release.aar', files)
      # Unrelated jars are still shipped; only the merged AARs are skipped.
      self.assertIn('jar/agent-classes.jar', files)


class PayloadCapabilityTest(unittest.TestCase):

  def test_agent_only_marker_is_detected(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = make_payload(Path(tmp))
      self.assertFalse(resources.agent_only_supported(root))
      (root / 'agent' / 'app_agent.dex').write_bytes(
        b'dex\n035\x00' + resources.AGENT_ONLY_MARKER + b'\x00' * 8)
      self.assertTrue(resources.agent_only_supported(root))
      report = resources.validate_resource_dir(root)
      self.assertTrue(report.agent_only)
      self.assertFalse(any('agent-only' in item for item in report.warnings))

  def test_agent_only_missing_marker_warns(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = make_payload(Path(tmp))
      report = resources.validate_resource_dir(root)
      self.assertFalse(report.agent_only)
      self.assertTrue(any('agent-only' in item for item in report.warnings))
      self.assertFalse(report.to_dict()['agent_only'])

  def test_archive_system_server_dex_warns(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = make_payload(Path(tmp))
      (root / 'agent' / 'system_server.dex').write_bytes(b'PK\x03\x04' + b'\x00' * 8)
      report = resources.validate_resource_dir(root)
      self.assertFalse(report.system_server_raw)
      self.assertTrue(any('raw dex' in item for item in report.warnings))
      self.assertIn('warnings', report.to_dict())


if __name__ == '__main__':
  unittest.main()
