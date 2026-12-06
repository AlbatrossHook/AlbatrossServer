import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from albatross.exceptions import PluginInjectionError
from albatross.plugin_inject import (
  InjectOptions,
  dex_contains_class,
  inject_plugin,
  plan_injection,
  resolve_plugin,
)
from albatross.plugin_source import PreparedPlugin


class FakeSystemServerClient:
  def __init__(self):
    self.init_calls = 0
    self.intercept_result = -1

  def init_intercept(self):
    self.init_calls += 1
    return self.intercept_result


class FakeDevice:
  is_root = True
  serial_no = 'fake-device'
  init_plugin_env = True

  def __init__(self):
    self.calls = []
    self.system_server_client = FakeSystemServerClient()
    self.attach_report = {}

  def wake_up(self):
    self.calls.append(('wake_up',))

  def launch(self, target, plugin_dex=None, plugin_class=None, plugin_lib=None,
             plugin_params=None, plugin_flags=0, activity=None, *, processes=None,
             component_types=None, namespace=None):
    self.calls.append(('launch', target, plugin_dex, plugin_class, plugin_lib, plugin_params,
                       plugin_flags, activity, processes, component_types, namespace))

  def launch_fast(self, target, plugin_dex, plugin_class, plugin_params=None, plugin_flags=0,
                  plugin_lib=None, raise_on_fail=False, *, processes=None, component_types=None,
                  namespace=None):
    self.calls.append(('launch_fast', target, plugin_dex, plugin_class, plugin_params,
                       plugin_flags, plugin_lib, raise_on_fail, processes, component_types,
                       namespace))
    return True

  def attach(self, target, plugin_dex, plugin_class, plugin_lib=None, plugin_params=None,
             plugin_flags=0, raise_on_fail=False, reload=False, report=None, namespace=None):
    self.calls.append(('attach', target, plugin_dex, plugin_class, plugin_lib, plugin_params,
                       plugin_flags, raise_on_fail, reload, namespace))
    if report is not None:
      report.update(self.attach_report)
    return [123]

  def stop_app(self, package):
    self.calls.append(('stop_app', package))

  def start_app(self, package):
    self.calls.append(('start_app', package))


def make_dex(tmp: Path, class_name='demo.TinyPlugin') -> Path:
  path = tmp / 'plugin.dex'
  descriptor = ('L' + class_name.replace('.', '/') + ';').encode()
  path.write_bytes(b'dex\n035\x00' + descriptor + b'\x00' * 16)
  return path


class DexClassCheckTest(unittest.TestCase):

  def test_finds_class_descriptor_in_dex(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      self.assertTrue(dex_contains_class(dex, 'demo.TinyPlugin'))
      self.assertFalse(dex_contains_class(dex, 'demo.Missing'))

  def test_zip_analytics(self):
    with tempfile.TemporaryDirectory() as tmp:
      path = Path(tmp) / 'plugin.apk'
      import zipfile
      with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('classes.dex', b'dex\n035\x00Ldemo/TinyPlugin;\x00')
      self.assertTrue(dex_contains_class(path, 'demo.TinyPlugin'))
      self.assertFalse(dex_contains_class(path, 'demo.Missing'))

  def test_unknown_file_returns_none(self):
    with tempfile.TemporaryDirectory() as tmp:
      path = Path(tmp) / 'not-a-dex'
      path.write_bytes(b'hello')
      self.assertIsNone(dex_contains_class(path, 'demo.TinyPlugin'))


class PlanInjectionTest(unittest.TestCase):

  def test_plan_validates_target_and_class(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      plan = plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class='demo.TinyPlugin',
                                          target='qing.albatross'))
      self.assertEqual('attach', plan['mode'])
      self.assertEqual('found', plan['class_check'])
      self.assertEqual(str(dex.resolve()), plan['plugin'])

  def test_missing_class_is_rejected(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      with self.assertRaises(PluginInjectionError):
        plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class='demo.Missing',
                                     target='qing.albatross'))

  def test_skip_class_check(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      plan = plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class='demo.Missing',
                                          target='qing.albatross', check_class=False))
      self.assertEqual('unknown', plan['class_check'])

  def test_launch_rejects_pid(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      with self.assertRaises(PluginInjectionError):
        plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class='demo.TinyPlugin',
                                     target='qing.albatross', mode='launch', pid=1))

  def test_attach_requires_target_or_pid(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      with self.assertRaises(PluginInjectionError):
        plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class='demo.TinyPlugin'))

  def test_agent_only_plan_has_no_plugin(self):
    plan = plan_injection(InjectOptions(plugin_dex=None, plugin_class=None,
                                        target='qing.albatross'))
    self.assertTrue(plan['agent_only'])
    self.assertIsNone(plan['plugin'])
    self.assertIsNone(plan['plugin_class'])
    self.assertEqual('unknown', plan['class_check'])

  def test_plugin_class_without_dex_is_rejected(self):
    with self.assertRaises(PluginInjectionError) as ctx:
      plan_injection(InjectOptions(plugin_dex=None, plugin_class='demo.TinyPlugin',
                                   target='qing.albatross'))
    self.assertIn('requires --plugin', str(ctx.exception))

  def test_plugin_options_without_dex_are_rejected(self):
    for kwargs in ({'plugin_params': 'p'}, {'plugin_lib': '/tmp/x.so'}, {'plugin_flags': 1}):
      with self.assertRaises(PluginInjectionError):
        plan_injection(InjectOptions(plugin_dex=None, plugin_class=None,
                                     target='qing.albatross', **kwargs))

  def test_plugin_without_class_is_rejected(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      with self.assertRaises(PluginInjectionError) as ctx:
        plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class=None,
                                     target='qing.albatross'))
      self.assertIn('build-plugin', str(ctx.exception))

  def test_planned_dex_allows_missing_file(self):
    plan = plan_injection(
      InjectOptions(plugin_dex='/tmp/planned-plugin.dex', plugin_class='demo.TinyPlugin',
                    target='qing.albatross'),
      allow_missing_dex=True,
    )
    self.assertEqual('planned', plan['class_check'])
    self.assertEqual('/tmp/planned-plugin.dex', plan['plugin'])

  def test_planned_dex_allows_missing_class(self):
    plan = plan_injection(
      InjectOptions(plugin_dex='/tmp/planned-plugin.dex', plugin_class=None,
                    target='qing.albatross'),
      allow_missing_dex=True, allow_missing_class=True,
    )
    self.assertIsNone(plan['plugin_class'])
    self.assertEqual('planned', plan['plugin_class_source'])
    self.assertEqual('planned', plan['class_check'])

  def test_sidecar_supplies_plugin_class(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      Path(str(dex) + '.json').write_text(
        json.dumps({'plugin_classes': ['demo.TinyPlugin'], 'plugin_class': 'demo.TinyPlugin'}),
        encoding='utf-8',
      )
      plan = plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class=None,
                                          target='qing.albatross'))
      self.assertEqual('demo.TinyPlugin', plan['plugin_class'])
      self.assertEqual('sidecar', plan['plugin_class_source'])
      self.assertEqual('found', plan['class_check'])

  def test_sidecar_with_multiple_classes_requires_explicit_choice(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      Path(str(dex) + '.json').write_text(
        json.dumps({'plugin_classes': ['demo.A', 'demo.B']}), encoding='utf-8',
      )
      with self.assertRaises(PluginInjectionError) as ctx:
        plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class=None,
                                     target='qing.albatross'))
      self.assertIn('multiple plugin classes', str(ctx.exception))

  def test_sidecar_selected_class_wins_over_multiple_candidates(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      Path(str(dex) + '.json').write_text(
        json.dumps({'plugin_classes': ['demo.TinyPlugin', 'demo.Other'],
                    'plugin_class': 'demo.TinyPlugin'}),
        encoding='utf-8',
      )
      plan = plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class=None,
                                          target='qing.albatross'))
      self.assertEqual('demo.TinyPlugin', plan['plugin_class'])

  def test_sidecar_effective_class_wins_over_stale_plugin_class(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      Path(str(dex) + '.json').write_text(
        json.dumps({'plugin_class': 'demo.Stale', 'effective_class': 'demo.TinyPlugin'}),
        encoding='utf-8',
      )
      plan = plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class=None,
                                          target='qing.albatross'))
      self.assertEqual('demo.TinyPlugin', plan['plugin_class'])

  def test_stale_sidecar_is_rejected(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      Path(str(dex) + '.json').write_text(
        json.dumps({'plugin_classes': ['demo.TinyPlugin'], 'sha256': '0' * 64}),
        encoding='utf-8',
      )
      with self.assertRaises(PluginInjectionError) as ctx:
        plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class=None,
                                     target='qing.albatross'))
      self.assertIn('stale', str(ctx.exception))

  def test_explicit_class_reports_cli_source(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      plan = plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class='demo.TinyPlugin',
                                          target='qing.albatross'))
      self.assertEqual('cli', plan['plugin_class_source'])

  def test_slashed_class_name_is_rejected(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      with self.assertRaises(PluginInjectionError) as ctx:
        plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class='demo/TinyPlugin',
                                     target='qing.albatross'))
      self.assertIn('dotted class name', str(ctx.exception))

  def test_activity_requires_agent_only_launch(self):
    with self.assertRaises(PluginInjectionError):
      plan_injection(InjectOptions(plugin_dex=None, plugin_class=None,
                                   target='qing.albatross', activity='.Main'))
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      with self.assertRaises(PluginInjectionError):
        plan_injection(InjectOptions(plugin_dex=str(dex), plugin_class='demo.TinyPlugin',
                                     target='qing.albatross', mode='launch',
                                     activity='.Main'))
    plan = plan_injection(InjectOptions(plugin_dex=None, plugin_class=None,
                                        target='qing.albatross', mode='launch',
                                        activity='.Main'))
    self.assertEqual('.Main', plan['activity'])


class InjectPluginTest(unittest.TestCase):

  def test_launch_dispatches_to_launch_fast(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      device = FakeDevice()
      result = inject_plugin(device, InjectOptions(
        plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross',
        mode='launch', plugin_params='p', plugin_flags=7,
      ))
      self.assertTrue(result['ok'])
      self.assertEqual('launch', result['mode'])
      self.assertEqual(0, len(result['pids']))
      kinds = [call[0] for call in device.calls]
      self.assertIn('wake_up', kinds)
      self.assertEqual(1, device.system_server_client.init_calls)
      launch = next(call for call in device.calls if call[0] == 'launch_fast')
      self.assertEqual('qing.albatross', launch[1])
      self.assertEqual('demo.TinyPlugin', launch[3])
      self.assertEqual('p', launch[4])
      self.assertEqual(7, launch[5])
      # 目标命名空间一路带到 device（launch_fast 负责按它选 agent dex/类名）
      self.assertEqual('qing.albatross', launch[10])

  def test_launch_passes_filters_to_launch_fast(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      device = FakeDevice()
      result = inject_plugin(device, InjectOptions(
        plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross',
        mode='launch', processes=' main , !:push ', component_types='activity,service',
      ))
      self.assertTrue(result['ok'])
      self.assertEqual('main,!:push', result['launch_processes'])
      self.assertEqual('activity,service', result['launch_component_types'])
      launch = next(call for call in device.calls if call[0] == 'launch_fast')
      self.assertEqual('main,!:push', launch[8])
      self.assertEqual('activity,service', launch[9])

  def test_agent_only_launch_passes_filters(self):
    device = FakeDevice()
    result = inject_plugin(device, InjectOptions(
      plugin_dex=None, plugin_class=None, target='qing.albatross', mode='launch',
      processes='main', component_types=None,
    ))
    self.assertTrue(result['ok'])
    launch = next(call for call in device.calls if call[0] == 'launch')
    self.assertEqual('main', launch[8])
    self.assertIsNone(launch[9])
    self.assertEqual('qing.albatross', launch[10])

  def test_filters_are_launch_only(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      with self.assertRaises(PluginInjectionError):
        plan_injection(InjectOptions(
          plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross',
          processes='main'))

  def test_invalid_filter_is_rejected_during_planning(self):
    with self.assertRaises(PluginInjectionError):
      plan_injection(InjectOptions(plugin_dex=None, plugin_class=None, target='qing.albatross',
                                   mode='launch', processes='a,,b'))
    with self.assertRaises(PluginInjectionError):
      plan_injection(InjectOptions(plugin_dex=None, plugin_class=None, target='qing.albatross',
                                   mode='launch', component_types='!'))

  def test_agent_only_launch_uses_launch_callback_path(self):
    device = FakeDevice()
    result = inject_plugin(device, InjectOptions(
      plugin_dex=None, plugin_class=None, target='qing.albatross', mode='launch',
      plugin_params=None, plugin_flags=0,
    ))
    self.assertTrue(result['ok'])
    self.assertTrue(result['agent_only'])
    self.assertEqual([], result['pids'])
    self.assertEqual(1, device.system_server_client.init_calls)
    launch = next(call for call in device.calls if call[0] == 'launch')
    self.assertEqual('qing.albatross', launch[1])
    self.assertIsNone(launch[2])
    self.assertEqual([], [call for call in device.calls if call[0] == 'launch_fast'])

  def test_agent_only_attach_passes_none_plugin(self):
    device = FakeDevice()
    result = inject_plugin(device, InjectOptions(
      plugin_dex=None, plugin_class=None, target='qing.albatross',
    ))
    self.assertTrue(result['ok'])
    self.assertEqual([123], result['pids'])
    attach = next(call for call in device.calls if call[0] == 'attach')
    self.assertEqual('qing.albatross', attach[1])
    self.assertIsNone(attach[2])
    self.assertIsNone(attach[3])
    self.assertEqual('qing.albatross', attach[9])

  def test_attach_package_and_pid(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      for options, expected in (
        (InjectOptions(plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross'), 'qing.albatross'),
        (InjectOptions(plugin_dex=str(dex), plugin_class='demo.TinyPlugin', pid=4321), 4321),
      ):
        device = FakeDevice()
        result = inject_plugin(device, options)
        self.assertTrue(result['ok'])
        self.assertEqual([123], result['pids'])
        attach = next(call for call in device.calls if call[0] == 'attach')
        self.assertEqual(expected, attach[1])

  def test_attach_restart_stops_and_starts(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      device = FakeDevice()
      result = inject_plugin(device, InjectOptions(
        plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross',
        restart=True, start_wait=0,
      ))
      self.assertTrue(result['ok'])
      kinds = [call[0] for call in device.calls]
      self.assertEqual(['wake_up', 'stop_app', 'start_app', 'attach'], kinds)

  def test_prepared_plugin_is_used_and_reported(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      prepared = PreparedPlugin(
        dex=str(dex), plugin_class='demo.TinyPlugin', source='/tmp/plugin-src',
        plugin_class_source='class-scan',
      )
      device = FakeDevice()
      result = inject_plugin(device, InjectOptions(
        plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross',
      ), prepared=prepared)
      self.assertTrue(result['ok'])
      self.assertEqual('/tmp/plugin-src', result['plugin_source'])
      self.assertEqual('demo.TinyPlugin', result['plugin_build']['plugin_class'])
      attach = next(call for call in device.calls if call[0] == 'attach')
      self.assertEqual(str(dex), attach[2])

  def test_resolve_plugin_source_compiles_before_planning(self):
    with tempfile.TemporaryDirectory() as tmp:
      source = Path(tmp) / 'src'
      source.mkdir()
      (source / 'TinyPlugin.java').write_text('class TinyPlugin {}', encoding='utf-8')
      prepared = PreparedPlugin(
        dex=str(Path(tmp) / 'plugin.dex'), plugin_class='demo.TinyPlugin', source=str(source),
        plugin_class_source='class-scan',
      )
      options = InjectOptions(
        plugin_dex=None, plugin_class=None, target='qing.albatross', plugin_source=str(source),
      )
      with mock.patch('albatross.plugin_source.prepare_plugin', return_value=prepared) as builder:
        resolved, result = resolve_plugin(options)
      self.assertEqual(prepared.dex, resolved.plugin_dex)
      self.assertEqual('demo.TinyPlugin', resolved.plugin_class)
      self.assertEqual('class-scan', resolved.plugin_class_source)
      self.assertIs(result, prepared)
      builder.assert_called_once()

  def test_launch_fails_when_plugin_environment_is_not_ready(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      device = FakeDevice()
      device.init_plugin_env = False
      with self.assertRaises(PluginInjectionError):
        inject_plugin(device, InjectOptions(
          plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross', mode='launch',
        ))
      self.assertFalse(any(call[0] == 'launch_fast' for call in device.calls))

  def test_launch_fails_when_intercept_init_returns_zero(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      device = FakeDevice()
      device.system_server_client.intercept_result = 0
      with self.assertRaises(PluginInjectionError):
        inject_plugin(device, InjectOptions(
          plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross', mode='launch',
        ))
      self.assertFalse(any(call[0] == 'launch_fast' for call in device.calls))

  def test_no_root_is_rejected(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      device = FakeDevice()
      device.is_root = False
      with self.assertRaises(PluginInjectionError):
        inject_plugin(device, InjectOptions(plugin_dex=str(dex), plugin_class='demo.TinyPlugin',
                                            target='qing.albatross'))
      self.assertEqual([], device.calls)

  def test_agent_only_requires_capable_payload(self):
    device = FakeDevice()
    with mock.patch('albatross.plugin_inject.payload_capabilities',
                    return_value=(False, True)):
      with self.assertRaises(PluginInjectionError) as ctx:
        inject_plugin(device, InjectOptions(
          plugin_dex=None, plugin_class=None, target='qing.albatross'))
    self.assertEqual('payload_capability', getattr(ctx.exception, 'code', None))
    self.assertEqual([], device.calls)

  def test_launch_requires_raw_system_server_dex(self):
    device = FakeDevice()
    with mock.patch('albatross.plugin_inject.payload_capabilities',
                    return_value=(True, False)):
      with self.assertRaises(PluginInjectionError) as ctx:
        inject_plugin(device, InjectOptions(
          plugin_dex=None, plugin_class=None, target='qing.albatross', mode='launch'))
    self.assertEqual('payload_capability', getattr(ctx.exception, 'code', None))
    self.assertEqual([], device.calls)

  def test_missing_plugin_lib_is_rejected(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      with self.assertRaises(PluginInjectionError):
        plan_injection(InjectOptions(
          plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross',
          plugin_lib=str(Path(tmp) / 'missing.so'),
        ))


class ReloadOptionTest(unittest.TestCase):

  def test_reload_is_passed_to_attach(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      device = FakeDevice()
      result = inject_plugin(device, InjectOptions(
        plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross',
        reload=True,
      ))
    self.assertTrue(result['ok'])
    self.assertTrue(result['reload'])
    attach = next(call for call in device.calls if call[0] == 'attach')
    # ('attach', target, dex, class, lib, params, flags, raise_on_fail, reload, namespace)
    self.assertTrue(attach[8])

  def test_reload_defaults_off(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      device = FakeDevice()
      inject_plugin(device, InjectOptions(
        plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross'))
    attach = next(call for call in device.calls if call[0] == 'attach')
    self.assertFalse(attach[8])

  def test_reload_rejects_launch_mode(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      with self.assertRaises(PluginInjectionError) as ctx:
        plan_injection(InjectOptions(
          plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross',
          mode='launch', reload=True,
        ))
    self.assertIn('--mode attach', str(ctx.exception))

  def test_reload_requires_plugin(self):
    with self.assertRaises(PluginInjectionError) as ctx:
      plan_injection(InjectOptions(plugin_dex=None, plugin_class=None,
                                   target='qing.albatross', reload=True))
    self.assertIn('requires --plugin', str(ctx.exception))

  def test_attach_report_is_merged_into_result(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      device = FakeDevice()
      device.attach_report = {'reloaded': [123], 'dex_changed': True,
                              'agent_stale': [123]}
      result = inject_plugin(device, InjectOptions(
        plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross',
        reload=True,
      ))
    self.assertEqual([123], result['reloaded'])
    self.assertEqual([123], result['agent_stale'])
    self.assertTrue(result['dex_changed'])
    self.assertNotIn('already_loaded', result)

  def test_already_loaded_is_reported(self):
    with tempfile.TemporaryDirectory() as tmp:
      dex = make_dex(Path(tmp))
      device = FakeDevice()
      device.attach_report = {'already_loaded': [123, 456], 'dex_changed': True}
      result = inject_plugin(device, InjectOptions(
        plugin_dex=str(dex), plugin_class='demo.TinyPlugin', target='qing.albatross'))
    self.assertEqual([123, 456], result['already_loaded'])
    self.assertNotIn('reloaded', result)


if __name__ == '__main__':
  unittest.main()
