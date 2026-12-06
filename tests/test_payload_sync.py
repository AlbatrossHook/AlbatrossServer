import importlib.util
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'script' / 'check_payload_sync.py'


def load_checker():
  spec = importlib.util.spec_from_file_location('_albatross_payload_check_test', SCRIPT)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def write_zip(path: Path, entries: dict[str, bytes]):
  path.parent.mkdir(parents=True, exist_ok=True)
  with zipfile.ZipFile(path, 'w') as archive:
    for name, data in entries.items():
      archive.writestr(name, data)


class PayloadSyncTest(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.root = Path(self.tmp.name) / 'resource'
    self.checker = load_checker()

  def tearDown(self):
    self.tmp.cleanup()

  def _make_aar(self, name='core-release.aar', classes=('qing/albatross/core/Foo.class',)):
    jar = io.BytesIO()
    with zipfile.ZipFile(jar, 'w') as archive:
      for entry in classes:
        archive.writestr(entry, b'\xca\xfe\xba\xbe')
    write_zip(self.root / 'jar' / name, {'classes.jar': jar.getvalue()})

  def _make_jar(self, classes=('qing/albatross/core/Foo.class',)):
    write_zip(self.root / 'jar' / 'albatross.jar',
              {entry: b'\xca\xfe\xba\xbe' for entry in classes})

  def test_jar_must_contain_every_aar_class(self):
    self._make_aar()
    self._make_jar()
    errors, warnings = self.checker.check_payload(self.root, android_repo=None, check_native=False)
    self.assertEqual([], errors)

    self._make_jar(classes=())
    errors, _ = self.checker.check_payload(self.root, android_repo=None, check_native=False)
    self.assertTrue(any('missing from albatross.jar' in error for error in errors), errors)

  def test_r_and_buildconfig_are_not_required(self):
    self._make_aar(classes=('qing/albatross/core/Foo.class',
                            'qing/albatross/core/R.class',
                            'qing/albatross/core/R$string.class',
                            'qing/albatross/core/BuildConfig.class'))
    self._make_jar(classes=('qing/albatross/core/Foo.class',))
    errors, _ = self.checker.check_payload(self.root, android_repo=None, check_native=False)
    self.assertEqual([], errors)

  def test_cross_repo_aar_mismatch_is_an_error(self):
    self._make_aar()
    self._make_jar()
    android = Path(self.tmp.name) / 'AlbatrossAndroid'
    write_zip(android / 'release' / 'core-release.aar', {'classes.jar': b'other'})
    errors, _ = self.checker.check_payload(self.root, android_repo=android, check_native=False)
    self.assertTrue(any('ship different AARs' in error for error in errors), errors)

  def test_cross_repo_so_mismatch_is_a_warning_unless_strict(self):
    self._make_aar()
    self._make_jar()
    android = Path(self.tmp.name) / 'AlbatrossAndroid'
    # Same AAR bytes as ours so only the .so differs.
    with zipfile.ZipFile(self.root / 'jar' / 'core-release.aar') as archive:
      aar_jar = archive.read('classes.jar')
    write_zip(android / 'release' / 'core-release.aar', {'classes.jar': aar_jar})
    write_zip(android / 'release' / 'jniLibs' / 'arm64-v8a' / 'libalbatross_base.so', {})
    (self.root / 'jniLibs' / 'arm64-v8a').mkdir(parents=True)
    (self.root / 'jniLibs' / 'arm64-v8a' / 'libalbatross_base.so').write_bytes(b'ours')

    errors, warnings = self.checker.check_payload(self.root, android_repo=android, check_native=False)
    self.assertEqual([], errors)
    self.assertTrue(any('so differs' in warning for warning in warnings), warnings)

    errors, _ = self.checker.check_payload(self.root, android_repo=android, strict=True,
                                           check_native=False)
    self.assertTrue(any('so differs' in error for error in errors), errors)

  def test_agent_payload_must_be_raw_dex(self):
    self._make_aar()
    self._make_jar()
    dex = self.root / 'agent' / 'app_agent.dex'
    dex.parent.mkdir(parents=True)
    dex.write_bytes(b'PK\x03\x04not-a-dex')
    errors, _ = self.checker.check_payload(self.root, android_repo=None, check_native=False)
    self.assertTrue(any('not a raw dex' in error for error in errors), errors)

    dex.write_bytes(b'dex\n035\0')
    errors, _ = self.checker.check_payload(self.root, android_repo=None, check_native=False)
    self.assertEqual([], errors)

  def test_missing_jar_is_reported(self):
    errors, _ = self.checker.check_payload(self.root, android_repo=None, check_native=False)
    self.assertTrue(any('missing merged compile artifact' in error for error in errors), errors)

  def test_missing_native_method_is_an_error(self):
    self._make_aar()
    self._make_jar()
    so = self.root / 'jniLibs' / 'arm64-v8a' / 'libalbatross_base.so'
    so.parent.mkdir(parents=True)
    # javap 需要真实 class 文件，这里直接给定声明清单，专测 so 侧比对逻辑。
    self.checker._native_methods = lambda jar, javap, classes=None: {
        'qing.albatross.nativehook.AlbNative': ['readInts']}

    so.write_bytes(b'no such method here')
    errors, warnings = self.checker.check_payload(self.root, android_repo=None, javap='javap')
    self.assertTrue(any('native method(s) not found' in error for error in errors), errors)
    self.assertEqual([], warnings)

    so.write_bytes(b'\x00readInts\x00')
    errors, warnings = self.checker.check_payload(self.root, android_repo=None, javap='javap')
    self.assertEqual([], errors)
    self.assertEqual([], warnings)


if __name__ == '__main__':
  unittest.main()
