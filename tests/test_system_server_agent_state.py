import unittest

from albatross import device


AGENT_DST = '/data/local/tmp/albatross_server.dex'
OLD_AGENT = '/data/local/tmp/albatross/system_server.dex'
EXPECTED_LIB = '/data/dalvik-cache/arm64/lib_XlaE6.so'


def maps_line(path, deleted=False):
  suffix = ' (deleted)' if deleted else ''
  return f'00000075\'8c0e7000-00000075\'8c6f1fff r-x 0 60b000 0 {path}{suffix}'


class FakeDevice:

  def __init__(self, maps, lib_dst=None):
    self.maps = maps
    if lib_dst is not None:
      self.lib_dst = lib_dst

  def root_shell(self, command):
    return self.maps


class SystemServerAgentStateTest(unittest.TestCase):

  def state(self, maps, agent_dst=AGENT_DST, check_lib=False, lib_dst=None):
    fake = FakeDevice(maps, lib_dst=lib_dst)
    return device.AlbatrossDevice._system_server_agent_state(
      fake, 1234, agent_dst, check_lib=check_lib)

  def test_same_agent_path_is_not_stale(self):
    self.assertEqual((True, False), self.state(maps_line(AGENT_DST)))

  def test_manager_path_differs_from_cli_path_is_stale(self):
    self.assertEqual((True, True), self.state(maps_line(OLD_AGENT)))

  def test_deleted_agent_mapping_is_stale(self):
    self.assertEqual((True, True), self.state(maps_line(AGENT_DST, deleted=True)))

  def test_multiple_agent_dex_paths_are_stale(self):
    maps = maps_line(AGENT_DST) + '\n' + maps_line(OLD_AGENT)
    self.assertEqual((True, True), self.state(maps))

  def test_base_lib_without_agent_dex_is_not_an_agent(self):
    # 只有 base lib、没有可识别的 agent dex（APK 形态/映射被隐藏）：无法问运行版本，
    # 不能当成"已注入且 stale"——那会让每次 agent 文件变化都去重启 system_server。
    self.assertEqual((False, False), self.state(maps_line('/data/local/tmp/albatross/libalbatross_base.so')))

  def test_no_agent(self):
    self.assertEqual((False, False), self.state('/system/bin/toybox r-x 0 0'))

  def test_dead_process(self):
    self.assertEqual((False, False), device.AlbatrossDevice._system_server_agent_state(
      FakeDevice(''), 0, AGENT_DST))

  def test_bytes_maps(self):
    self.assertEqual((True, False), self.state(maps_line(AGENT_DST).encode()))

  def test_same_agent_and_expected_lib_is_not_stale(self):
    maps = maps_line(AGENT_DST) + '\n' + maps_line(EXPECTED_LIB)
    self.assertEqual((True, False), self.state(maps, check_lib=True, lib_dst=EXPECTED_LIB))

  def test_expected_lib_missing_is_stale_when_checked(self):
    self.assertEqual((True, True), self.state(maps_line(AGENT_DST), check_lib=True, lib_dst=EXPECTED_LIB))

  def test_expected_lib_deleted_is_stale_when_checked(self):
    maps = maps_line(AGENT_DST) + '\n' + maps_line(EXPECTED_LIB, deleted=True)
    self.assertEqual((True, True), self.state(maps, check_lib=True, lib_dst=EXPECTED_LIB))

  def test_lib_not_checked_by_default(self):
    self.assertEqual((True, False), self.state(maps_line(AGENT_DST), lib_dst=EXPECTED_LIB))

  def test_app_packages_named_albatross_are_not_an_agent(self):
    # system_server 会 mmap 已安装应用的 base.apk；包名里带 albatross（我们的 demo/容器）
    # 不能让"已注入"变成恒真——否则没注入也会因为 agent 文件变化去重启 system_server。
    maps = '\n'.join([
      maps_line('/data/app/~~i9vR==/dev.albatross.container-GiFP==/base.apk'),
      maps_line('/data/app/~~YQBO==/qing.albatross-25IS==/base.apk'),
    ])
    self.assertEqual((False, False), self.state(maps))

  def test_custom_agent_dst_is_detected(self):
    dst = '/data/local/tmp/agent.dex'
    self.assertEqual((True, False), self.state(maps_line(dst), agent_dst=dst))

  def test_jar_agent_at_configured_dst_is_detected(self):
    dst = '/data/local/tmp/system_abc.jar'
    self.assertEqual((True, False), self.state(maps_line(dst), agent_dst=dst))

  def test_jar_outside_whitelist_is_not_an_agent(self):
    self.assertEqual((False, False), self.state(maps_line('/data/local/tmp/other.jar')))

  def test_inmemory_agent_dex_is_detected(self):
    # FLAG_ANTI_DETECTION / zip 里 deflate 的 classes*.dex 走 ExtractToMemMap：maps 里只有
    # 匿名映射，源文件写在映射名里；不认它就会把已注入的进程当成"没注入"。
    maps = maps_line('[anon:dalvik-classes.dex extracted in memory from %s]' % AGENT_DST)
    self.assertEqual((True, False), self.state(maps))

  def test_inmemory_agent_dex_with_entry_suffix_is_detected(self):
    maps = maps_line('[anon:dalvik-classes3.dex extracted in memory from %s!classes3.dex]' % AGENT_DST)
    self.assertEqual((True, False), self.state(maps))

  def test_inmemory_agent_dex_at_custom_dst_is_detected(self):
    dst = '/data/local/tmp/agent.apk'
    maps = maps_line('[anon:dalvik-classes.dex extracted in memory from %s]' % dst)
    self.assertEqual((True, False), self.state(maps, agent_dst=dst))

  def test_inmemory_app_dex_is_not_an_agent(self):
    # system_server 里 app 的 base.apk 也全是这种形态，不能算 agent。
    maps = '\n'.join([
      maps_line('[anon:dalvik-classes.dex extracted in memory from '
                '/data/app/~~YQBO==/qing.albatross-25IS==/base.apk!classes.dex]'),
      maps_line('[anon:dalvik-classes2.dex extracted in memory from '
                '/data/app/~~i9vR==/dev.albatross.container-GiFP==/base.apk!classes2.dex]'),
    ])
    self.assertEqual((False, False), self.state(maps))

  def test_inmemory_anon_without_source_is_not_an_agent(self):
    maps = maps_line('[anon:dalvik-DEX data]') + '\n' + maps_line('[anon:dalvik-jit-code-cache]')
    self.assertEqual((False, False), self.state(maps))


if __name__ == '__main__':
  unittest.main()
