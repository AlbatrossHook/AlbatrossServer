import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import albatross.common as common
from albatross.common import Configuration
from albatross.exceptions import ResourceNotFound
from albatross.wrapper import cached_class_property
from tests.payload_helpers import make_payload

# Every cached descriptor on Configuration that depends on the config file or
# the environment must be reset between tests (the descriptors cache on the
# class by design).
CONFIG_PROPERTIES = (
  'config', 'config_path', 'config_dir', 'resource_dir', 'jni_libs', 'agent_dir',
  'system_server_agent_file', 'app_agent_file', 'adb', 'server_path_map',
  'lib_name', 'namespace', 'albatross_class_name', 'clear_history_launch', 'albatross_agent_class',
  'albatross_register_func', 'system_server_agent_dst', 'app_agent_name',
  'app_plugin_home', 'support_abi_list', 'server_dst_path', 'lib_path',
  'mount_path', 'server_port', 'system_server_address', 'system_server_init_class',
  'system_server_listen_address', 'abi_lib_names',
)


def reset_configuration() -> None:
  for name in CONFIG_PROPERTIES:
    cached_class_property.delete(Configuration, name)


class ConfigurationTest(unittest.TestCase):

  def setUp(self):
    self._temp = tempfile.TemporaryDirectory()
    self.addCleanup(self._temp.cleanup)
    self.tmp = Path(self._temp.name)
    self.home = self.tmp / 'home'
    self.home.mkdir()
    # Isolate from the developer's albatross_config_local.toml: point the
    # package module at a pristine copy of the default config, laid out like
    # <repo>/albatross-python/albatross/.
    self.repo = self.tmp / 'repo'
    self.pkg_dir = self.repo / 'albatross-python' / 'albatross'
    self.pkg_dir.mkdir(parents=True)
    shutil.copy2(Path(common.__file__).with_name('albatross_config.toml'), self.pkg_dir / 'albatross_config.toml')
    common_file = self.pkg_dir / 'common.py'
    common_file.write_text('', encoding='utf-8')
    file_patcher = mock.patch.object(common, '__file__', str(common_file))
    file_patcher.start()
    self.addCleanup(file_patcher.stop)
    patcher = mock.patch.dict(os.environ, {'HOME': str(self.home)}, clear=True)
    patcher.start()
    self.addCleanup(patcher.stop)
    reset_configuration()
    self.addCleanup(reset_configuration)

  def _write_config(self, text: str) -> Path:
    path = self.tmp / 'albatross_config.toml'
    path.write_text(text, encoding='utf-8')
    os.environ['ALBATROSS_CONFIG'] = str(path)
    return path

  def test_first_use_bootstraps_a_user_config_with_random_names(self):
    config = Configuration.config
    self.assertIs(config, Configuration.config)
    config_file = self.home / '.albatross' / 'albatross_config.toml'
    self.assertTrue(config_file.is_file(), config_file)
    self.assertEqual(str(config_file), Configuration.config_path)
    self.assertRegex(config['lib_name'], r'^lib[A-Za-z0-9_]{3,6}\.so$')
    self.assertNotEqual('libalbatross_base.so', config['lib_name'])
    # 名字改成"每设备生成"：bootstrap 只记 random，实际文件名由 device.py 首次
    # 接触设备时生成并持久化（8~12 位随机；旧的 3 位固定模式可被暴力枚举）。
    self.assertEqual('random', config['app_agent_name'])
    self.assertRegex(common.generate_app_agent_name(), r'^framework-[A-Za-z0-9_]{8,12}\.jar$')
    self.assertTrue(config['system_server_agent_file'].startswith('/data/local/tmp/system_'))
    self.assertTrue(config['system_server_agent_file'].endswith('.jar'))

  def test_bootstrap_is_not_written_when_the_config_already_exists(self):
    config = self._write_config('lib_name = "libcustom.so"\nserver_port = 20001\n')
    original = config.read_text(encoding='utf-8')
    self.assertEqual('libcustom.so', Configuration.lib_name)
    self.assertEqual(20001, Configuration.server_port)
    self.assertEqual(str(config), Configuration.config_path)
    self.assertEqual(original, config.read_text(encoding='utf-8'))
    self.assertFalse((self.home / '.albatross' / 'albatross_config.toml').exists())

  def test_configured_resource_dir_wins_over_environment(self):
    configured = self.tmp / 'configured'
    from_env = self.tmp / 'from-env'
    configured.mkdir()
    from_env.mkdir()
    self._write_config(f'resource_dir = "{configured}"\n')
    os.environ['ALBATROSS_RESOURCE_DIR'] = str(from_env)
    self.assertEqual(str(configured) + os.sep, Configuration.resource_dir)
    self.assertEqual(str(configured) + os.sep, Configuration.jni_libs[:len(str(configured)) + 1])
    self.assertTrue(Configuration.jni_libs.endswith('jniLibs/'))
    self.assertTrue(Configuration.agent_dir.endswith('agent/'))

  def test_environment_resource_dir_is_normalized_with_trailing_separator(self):
    payload = make_payload(self.tmp / 'payload', abis=('arm64-v8a',))
    os.environ['ALBATROSS_RESOURCE_DIR'] = str(payload)
    self.assertEqual(str(payload) + os.sep, Configuration.resource_dir)
    self.assertTrue(Configuration.resource_dir.endswith(os.sep))

  def test_namespace_comes_from_resource_manifest(self):
    """发布 wheel 里的 resource/namespace.json 是开箱即用的默认命名空间。"""
    payload = make_payload(self.tmp / 'payload', abis=('arm64-v8a',))
    (payload / 'namespace.json').write_text('{"namespace": "albns.test"}', encoding='utf-8')
    os.environ['ALBATROSS_RESOURCE_DIR'] = str(payload)
    self.assertEqual('albns.test', Configuration.namespace)
    # 类简单名也按命名空间映射（class_map），不再固定为 Albatross/AppInjectAgent
    from albatross import class_map
    self.assertEqual(
      'albns/test/' + class_map.map_relative('albns.test', 'core/Albatross'),
      Configuration.albatross_class_name)
    self.assertEqual(
      'albns/test/' + class_map.map_relative('albns.test', 'app/agent/AppInjectAgent'),
      Configuration.albatross_agent_class)
    self.assertEqual(
      'albns/test/' + class_map.map_relative(
        'albns.test', 'android/system_server/SystemServerInjectAgent'),
      Configuration.system_server_init_class)

  def test_configured_namespace_wins_over_resource_manifest(self):
    payload = make_payload(self.tmp / 'payload', abis=('arm64-v8a',))
    (payload / 'namespace.json').write_text('{"namespace": "albns.test"}', encoding='utf-8')
    os.environ['ALBATROSS_RESOURCE_DIR'] = str(payload)
    self._write_config('namespace = "kq7m.zz9"\n')
    self.assertEqual('kq7m.zz9', Configuration.namespace)

  def test_namespace_env_wins_over_config_and_manifest(self):
    payload = make_payload(self.tmp / 'payload', abis=('arm64-v8a',))
    (payload / 'namespace.json').write_text('{"namespace": "albns.test"}', encoding='utf-8')
    os.environ['ALBATROSS_RESOURCE_DIR'] = str(payload)
    self._write_config('namespace = "from.toml"\n')
    os.environ['ALBATROSS_NAMESPACE'] = 'from.env'
    self.assertEqual('from.env', Configuration.namespace)

  def test_invalid_resource_namespace_manifest_falls_back_to_canonical(self):
    for text in ('not json', '{}', '{"namespace": ""}'):
      payload = make_payload(self.tmp / f'payload-{abs(hash(text))}', abis=('arm64-v8a',))
      (payload / 'namespace.json').write_text(text, encoding='utf-8')
      os.environ['ALBATROSS_RESOURCE_DIR'] = str(payload)
      reset_configuration()
      self.assertEqual('qing.albatross', Configuration.namespace, text)

  def test_missing_configured_resource_dir_falls_through(self):
    payload = make_payload(self.tmp / 'payload', abis=('arm64-v8a',))
    self._write_config(f'resource_dir = "{self.tmp / "does-not-exist"}"\n')
    os.environ['ALBATROSS_RESOURCE_DIR'] = str(payload)
    self.assertEqual(str(payload) + os.sep, Configuration.resource_dir)

  def test_source_checkout_payload_is_found_without_configuration(self):
    source = self.repo / 'resource'
    source.mkdir()
    reset_configuration()
    self.assertEqual(str(source) + os.sep, Configuration.resource_dir)

  def test_missing_payload_raises_actionable_error(self):
    with mock.patch('albatross.common.resources.find_resource_dir', return_value=None):
      with self.assertRaises(ResourceNotFound) as caught:
        _ = Configuration.resource_dir
    message = str(caught.exception)
    self.assertIn('ALBATROSS_RESOURCE_DIR', message)
    self.assertIn('script/build_wheel.py', message)

  def test_config_dir_defaults_to_home(self):
    self.assertEqual(str(self.home / '.albatross') + os.sep, Configuration.config_dir)
    self.assertTrue((self.home / '.albatross').is_dir())


if __name__ == '__main__':
  unittest.main()
