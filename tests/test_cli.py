import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import albatross
from albatross import cli
from tests.env_helpers import pythonpath
from tests.payload_helpers import make_payload

REPO = Path(__file__).resolve().parents[1]
PACKAGE_PARENT = REPO / 'albatross-python'
VERSION = albatross.__version__

_COPY_IGNORE = shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo', 'albatross_config_local.toml', '_resources')


class CliTest(unittest.TestCase):

  def setUp(self):
    self._temp = tempfile.TemporaryDirectory()
    self.addCleanup(self._temp.cleanup)
    self.tmp = Path(self._temp.name)
    self.home = self.tmp / 'home'
    self.home.mkdir()
    self.payload = make_payload(self.tmp / 'payload')
    # Bypass the developer's albatross-python/albatross/albatross_config_local.toml
    # so the subprocess behaves like a clean install.
    self.config_path = self.tmp / 'albatross_config.toml'
    self.config_path.write_text('lib_name = "libalbatross_base.so"\n', encoding='utf-8')

  def run_cli(self, *args, extra_env=None, python_path=None, cwd=None):
    env = {
      'HOME': str(self.home),
      'PATH': os.environ.get('PATH', ''),
      'LANG': os.environ.get('LANG', 'C.UTF-8'),
      'PYTHONPATH': pythonpath(python_path or PACKAGE_PARENT),
      'PYTHONIOENCODING': 'utf-8',
      'PYTHONNOUSERSITE': '1',
      'ALBATROSS_CONFIG': str(self.config_path),
    }
    if extra_env:
      env.update(extra_env)
    return subprocess.run(
      [sys.executable, '-m', 'albatross', *args],
      cwd=str(cwd or self.home), env=env, capture_output=True, text=True, timeout=120,
    )

  def test_version(self):
    proc = self.run_cli('--version')
    self.assertEqual(0, proc.returncode, proc.stderr)
    self.assertIn(albatross.__version__, proc.stdout)

  def test_no_arguments_prints_help(self):
    proc = self.run_cli()
    self.assertEqual(0, proc.returncode, proc.stderr)
    self.assertIn('doctor', proc.stdout)
    self.assertIn('unpack-resources', proc.stdout)

  def test_doctor_ok_with_bundled_style_payload(self):
    proc = self.run_cli(
      'doctor', '--json', '--no-adb',
      extra_env={'ALBATROSS_RESOURCE_DIR': str(self.payload)},
    )
    self.assertEqual(0, proc.returncode, proc.stderr)
    report = json.loads(proc.stdout)
    self.assertTrue(report['ok'], report)
    self.assertTrue(report['resources']['ok'], report['resources'])
    self.assertEqual(['arm64-v8a', 'armeabi-v7a', 'x86_64', 'x86'], report['resources']['abis'])
    self.assertTrue(report['config']['ok'])

  def test_doctor_reports_aar_only_support_class(self):
    from albatross.plugin_builder import SUPPORT_CLASS
    classes = io.BytesIO()
    with zipfile.ZipFile(classes, 'w') as archive:
      archive.writestr(SUPPORT_CLASS, b'')
    aar = self.payload / 'jar' / 'annotation-release.aar'
    with zipfile.ZipFile(aar, 'w') as archive:
      archive.writestr('classes.jar', classes.getvalue())
    proc = self.run_cli(
      'doctor', '--json', '--no-adb',
      extra_env={'ALBATROSS_RESOURCE_DIR': str(self.payload)},
    )
    self.assertEqual(0, proc.returncode, proc.stderr)
    report = json.loads(proc.stdout)
    self.assertTrue(report['toolchain']['support_class'], report['toolchain'])
    self.assertEqual(str(self.config_path), report['config']['path'])

  def test_doctor_fails_and_lists_missing_files_for_incomplete_payload(self):
    empty = self.tmp / 'empty-resource'
    empty.mkdir()
    proc = self.run_cli(
      'doctor', '--json', '--no-adb',
      extra_env={'ALBATROSS_RESOURCE_DIR': str(empty)},
    )
    self.assertEqual(1, proc.returncode, proc.stdout)
    report = json.loads(proc.stdout)
    self.assertFalse(report['ok'])
    self.assertFalse(report['resources']['ok'])
    missing = report['resources']['missing']
    self.assertIn('agent/app_agent.dex', missing)
    self.assertIn('jniLibs/arm64-v8a/albatross_server', missing)

  def test_resources_command(self):
    proc = self.run_cli(
      'resources', '--json',
      extra_env={'ALBATROSS_RESOURCE_DIR': str(self.payload)},
    )
    self.assertEqual(0, proc.returncode, proc.stderr)
    report = json.loads(proc.stdout)
    self.assertTrue(report['ok'])
    self.assertEqual(str(self.payload) + os.sep, report['root'])

  def test_unpack_resources_and_reuse_the_copy(self):
    destination = self.tmp / 'unpacked'
    proc = self.run_cli(
      'unpack-resources', str(destination),
      extra_env={'ALBATROSS_RESOURCE_DIR': str(self.payload)},
    )
    self.assertEqual(0, proc.returncode, proc.stderr)
    for relative in (
      'jniLibs/arm64-v8a/albatross_server',
      'jniLibs/arm64-v8a/libalbatross_base.so',
      'agent/app_agent.dex',
      'agent/system_server.dex',
      'plugins/plugin_demo.apk',
    ):
      self.assertTrue((destination / relative).is_file(), relative)

    proc = self.run_cli(
      'unpack-resources', str(destination),
      extra_env={'ALBATROSS_RESOURCE_DIR': str(self.payload)},
    )
    self.assertEqual(1, proc.returncode)
    self.assertIn('--force', proc.stderr)

    proc = self.run_cli(
      'unpack-resources', str(destination), '--force',
      extra_env={'ALBATROSS_RESOURCE_DIR': str(self.payload)},
    )
    self.assertEqual(0, proc.returncode, proc.stderr)

    proc = self.run_cli(
      'doctor', '--json', '--no-adb',
      extra_env={'ALBATROSS_RESOURCE_DIR': str(destination)},
    )
    self.assertEqual(0, proc.returncode, proc.stdout)
    self.assertTrue(json.loads(proc.stdout)['resources']['ok'])

  def test_config_show_and_set(self):
    config = self.tmp / 'config.toml'
    config.write_text('lib_name = "libx.so"\n', encoding='utf-8')
    proc = self.run_cli('config', 'show', '--json', extra_env={'ALBATROSS_CONFIG': str(config)})
    self.assertEqual(0, proc.returncode, proc.stderr)
    report = json.loads(proc.stdout)
    self.assertEqual('libx.so', report['config']['lib_name'])

    proc = self.run_cli('config', 'set', 'lib_name', '"liby.so"',
                        extra_env={'ALBATROSS_CONFIG': str(config)})
    self.assertEqual(0, proc.returncode, proc.stderr)
    self.assertIn('liby.so', config.read_text())
    self.assertTrue((self.tmp / 'config.toml.bak').is_file())

  def test_resources_accepts_an_explicit_directory(self):
    proc = self.run_cli('resources', str(self.payload), '--json')
    self.assertEqual(0, proc.returncode, proc.stderr)
    report = json.loads(proc.stdout)
    self.assertTrue(report['ok'], report)

  def test_installed_layout_without_payload_prints_actionable_error(self):
    site = self.tmp / 'site'
    shutil.copytree(PACKAGE_PARENT / 'albatross', site / 'albatross', ignore=_COPY_IGNORE)
    # No repo/resource fallback is reachable from this copied package.
    proc = self.run_cli('resources', python_path=site)
    self.assertEqual(1, proc.returncode)
    self.assertIn('ALBATROSS_RESOURCE_DIR', proc.stderr)
    self.assertIn('script/build_wheel.py', proc.stderr)

    proc = self.run_cli('doctor', '--json', '--no-adb', python_path=site)
    self.assertEqual(1, proc.returncode)
    report = json.loads(proc.stdout)
    self.assertFalse(report['ok'])
    self.assertFalse(report['resources']['ok'])
    self.assertIn('ALBATROSS_RESOURCE_DIR', report['resources']['missing'][0])


def _write_executable(path: Path) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
  path.chmod(0o755)


def _make_fake_aar(path: Path) -> None:
  classes = io.BytesIO()
  with zipfile.ZipFile(classes, 'w') as archive:
    archive.writestr('demo/Stub.class', b'')
  path.parent.mkdir(parents=True, exist_ok=True)
  with zipfile.ZipFile(path, 'w') as archive:
    archive.writestr('classes.jar', classes.getvalue())


class PluginCliTest(unittest.TestCase):

  def setUp(self):
    self._temp = tempfile.TemporaryDirectory()
    self.addCleanup(self._temp.cleanup)
    self.tmp = Path(self._temp.name)

  def run_main(self, *args):
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
      code = cli.main(list(args))
    return code, stdout.getvalue(), stderr.getvalue()

  def test_build_plugin_dry_run_json(self):
    sdk = self.tmp / 'sdk'
    platform = sdk / 'platforms' / 'android-35'
    platform.mkdir(parents=True)
    (platform / 'android.jar').write_bytes(b'')
    _write_executable(sdk / 'build-tools' / '35.0.0' / 'd8')
    javac = self.tmp / 'jdk' / 'bin' / 'javac'
    _write_executable(javac)
    resource = self.tmp / 'resource'
    _make_fake_aar(resource / 'jar' / 'annotation-release.aar')
    source = self.tmp / 'src' / 'demo' / 'Foo.java'
    source.parent.mkdir(parents=True)
    source.write_text('package demo; public class Foo {}', encoding='utf-8')

    previous = os.getcwd()
    os.chdir(self.tmp)
    try:
      code, stdout, stderr = self.run_main(
        'build-plugin', str(source), '-o', str(self.tmp / 'Foo.dex'),
        '--resource', str(resource), '--android-sdk', str(sdk),
        '--javac', str(javac), '--d8', str(sdk / 'build-tools' / '35.0.0' / 'd8'),
        '--dry-run', '--json',
      )
    finally:
      os.chdir(previous)
    self.assertEqual(0, code, stderr)
    report = json.loads(stdout)
    self.assertTrue(report['dry_run'])
    self.assertTrue(any('javac' in command[0] for command in report['commands']), report['commands'])
    self.assertTrue(any('d8' in command[0] for command in report['commands']), report['commands'])
    d8 = next(command for command in report['commands'] if 'd8' in command[0])
    self.assertIn('--min-api', d8)
    self.assertEqual('26', d8[d8.index('--min-api') + 1])
    self.assertTrue(any('annotation-release-classes.jar' in item for item in report['classpath']))

  def test_build_plugin_json_keeps_chinese(self):
    from albatross.plugin_builder import BuildResult
    result = BuildResult(
      output=str(self.tmp / '插件.dex'), source=str(self.tmp / '中文源码'),
      classes=0, size=0, dry_run=True, tools={},
      manifest_metadata={'plugin_name': '中文插件'},
    )
    with mock.patch('albatross.plugin_builder.build_plugin', return_value=result):
      code, stdout, stderr = self.run_main(
        'build-plugin', str(self.tmp / '中文源码'), '--json')
    self.assertEqual(0, code, stderr)
    self.assertIn('中文插件', stdout)
    self.assertNotIn('\\u', stdout)

  def _source_fixture(self):
    sdk = self.tmp / 'sdk'
    platform = sdk / 'platforms' / 'android-35'
    platform.mkdir(parents=True)
    (platform / 'android.jar').write_bytes(b'')
    d8 = sdk / 'build-tools' / '35.0.0' / 'd8'
    _write_executable(d8)
    javac = self.tmp / 'jdk' / 'bin' / 'javac'
    _write_executable(javac)
    resource = self.tmp / 'resource'
    _make_fake_aar(resource / 'jar' / 'annotation-release.aar')
    source = self.tmp / 'src' / 'demo' / 'TinyPlugin.java'
    source.parent.mkdir(parents=True)
    source.write_text(
      'package demo;\n'
      'import qing.albatross.agent.AlbatrossPlugin;\n'
      'import qing.albatross.server.UnixRpcInstance;\n'
      'public class TinyPlugin extends AlbatrossPlugin {\n'
      '  public TinyPlugin(String a, String b, int c) { super(a, b, c); }\n'
      '  public boolean load(UnixRpcInstance a) { return super.load(a); }\n'
      '}\n', encoding='utf-8')
    return sdk, javac, d8, resource, source.parent.parent

  def test_build_plugin_source_dir_dry_run_detects_class(self):
    sdk, javac, d8, resource, source_dir = self._source_fixture()
    code, stdout, stderr = self.run_main(
      'build-plugin', str(source_dir), '--resource', str(resource),
      '--android-sdk', str(sdk), '--javac', str(javac), '--d8', str(d8),
      '--dry-run', '--json',
    )
    self.assertEqual(0, code, stderr)
    report = json.loads(stdout)
    self.assertEqual('demo.TinyPlugin', report['plugin_class'])
    self.assertEqual('class-scan', report['plugin_class_source'])

  def test_build_plugin_cache_output_flags_and_json(self):
    from albatross.plugin_builder import BuildOptions, resolve_toolchain
    try:
      resolve_toolchain(BuildOptions(source=str(self.tmp), cwd=str(self.tmp)))
    except Exception:
      self.skipTest('javac/d8/android.jar not available')
    source = self.tmp / 'cache_src' / 'demo' / 'Plain.java'
    source.parent.mkdir(parents=True)
    source.write_text('package demo; public class Plain {}', encoding='utf-8')
    source_dir = source.parent.parent
    cache = self.tmp / 'cache'
    output = self.tmp / 'cache_out.dex'
    args = ('build-plugin', str(source_dir), '-o', str(output),
            '--no-metadata', '--no-resource-jars', '--json')
    previous = os.getcwd()
    os.chdir(self.tmp)
    try:
      with mock.patch.dict(os.environ, {'ALBATROSS_PLUGIN_CACHE': str(cache)}):
        code, stdout, stderr = self.run_main(*args)
        self.assertEqual(0, code, stderr)
        first = json.loads(stdout)
        self.assertFalse(first['cached'])
        self.assertEqual(str(output.resolve()), first['output'])
        self.assertIsNone(first['sidecar'])
        self.assertFalse(Path(str(output) + '.json').exists())
        for key in ('plugin_classes', 'manifest_plugin_class', 'classpath',
                    'support_sources', 'dry_run', 'work_dir', 'fingerprint'):
          self.assertIn(key, first)

        # No flag needed: an unchanged source is a cache hit by default.
        code, stdout, stderr = self.run_main(*args)
        self.assertEqual(0, code, stderr)
        second = json.loads(stdout)
        self.assertTrue(second['cached'])
        self.assertTrue(output.is_file())

        # --no-cache goes through the same path but always compiles.
        code, stdout, stderr = self.run_main(*args, '--no-cache')
        self.assertEqual(0, code, stderr)
        rebuilt = json.loads(stdout)
        self.assertFalse(rebuilt['cached'])
        self.assertEqual(second['fingerprint'], rebuilt['fingerprint'])

        code, stdout, stderr = self.run_main(
          'build-plugin', str(source_dir), '--require-plugin-class',
          '--no-resource-jars', '--json',
        )
        self.assertEqual(1, code, stderr)
        self.assertIn('no AlbatrossPlugin', stderr)
    finally:
      os.chdir(previous)

  def test_inject_source_dir_dry_run_json(self):
    sdk, javac, d8, resource, source_dir = self._source_fixture()
    code, stdout, stderr = self.run_main(
      'inject', 'qing.albatross', '--plugin', str(source_dir),
      '--resource', str(resource), '--android-sdk', str(sdk),
      '--javac', str(javac), '--d8', str(d8), '--dry-run', '--json',
    )
    self.assertEqual(0, code, stderr)
    plan = json.loads(stdout)
    self.assertEqual('demo.TinyPlugin', plan['plugin_class'])
    self.assertEqual('planned', plan['class_check'])
    self.assertEqual(str(source_dir), plan['plugin_source'])
    self.assertTrue(any('javac' in command[0] for command in plan['plugin_build']['commands']))
    self.assertTrue(any('d8' in command[0] for command in plan['plugin_build']['commands']))

  def test_inject_dry_run_json(self):
    dex = self.tmp / 'plugin.dex'
    dex.write_bytes(b'dex\n035\x00Ldemo/TinyPlugin;\x00')
    code, stdout, stderr = self.run_main(
      'inject', 'qing.albatross', '--plugin', str(dex),
      '--plugin-class', 'demo.TinyPlugin', '--dry-run', '--json',
    )
    self.assertEqual(0, code, stderr)
    plan = json.loads(stdout)
    self.assertEqual('inject', plan['command'])
    self.assertTrue(plan['dry_run'])
    self.assertEqual('attach', plan['mode'])
    self.assertEqual('qing.albatross', plan['target'])
    self.assertEqual('found', plan['class_check'])
    self.assertEqual('cli', plan['plugin_class_source'])

  def test_inject_dry_run_json_keeps_chinese_readable(self):
    dex_dir = self.tmp / '插件'
    dex_dir.mkdir()
    dex = dex_dir / 'plugin.dex'
    dex.write_bytes(b'dex\n035\x00Ldemo/TinyPlugin;\x00')
    code, stdout, stderr = self.run_main(
      'inject', 'qing.albatross', '--plugin', str(dex),
      '--plugin-class', 'demo.TinyPlugin', '--plugin-params', '中文参数',
      '--dry-run', '--json',
    )
    self.assertEqual(0, code, stderr)
    self.assertIn('中文参数', stdout)
    self.assertNotIn('\\u', stdout)

  def test_inject_console_json_emits_command_event(self):
    from unittest import mock

    device = mock.Mock()
    result = {
      'ok': True, 'pids': [123], 'mode': 'attach', 'target': 'qing.albatross',
      'device': 'fake',
    }
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.plugin_inject.inject_plugin', return_value=result), \
        mock.patch('albatross.rpc_console.connect_and_run_device', return_value=0):
      code, stdout, stderr = self.run_main(
        'inject', 'qing.albatross', '-s', 'fake', '--json', '-c', 'rpc getuid',
      )
    self.assertEqual(0, code, stderr)
    event = json.loads(stdout.splitlines()[0])
    self.assertEqual('inject', event['command'])
    self.assertEqual([123], event['pids'])

  def test_exit_code_for_a_lost_device_lock_is_busy(self):
    class Lost(Exception):
      code = 'device_lock_lost'

    self.assertEqual(3, cli._exit_code(Lost()))

  def test_build_info_json_reports_when_provenance_is_missing(self):
    from unittest import mock

    with mock.patch('albatross.cli.get_build_info', return_value={}):
      code, stdout, stderr = self.run_main('build-info', '--json')
    self.assertEqual(0, code, stderr)
    report = json.loads(stdout)
    self.assertFalse(report['available'])
    self.assertIn('reason', report)

  def test_build_info_json_keeps_the_manifest_when_available(self):
    from unittest import mock

    sample = {'version': '9.9.9', 'server': {'commit': 'abcdef1'}}
    with mock.patch('albatross.cli.get_build_info', return_value=sample):
      code, stdout, stderr = self.run_main('build-info', '--json')
    self.assertEqual(0, code, stderr)
    report = json.loads(stdout)
    self.assertTrue(report['available'])
    self.assertEqual('abcdef1', report['server']['commit'])

  def test_inject_dry_run_reload(self):
    dex = self.tmp / 'plugin.dex'
    dex.write_bytes(b'dex\n035\x00Ldemo/TinyPlugin;\x00')
    code, stdout, stderr = self.run_main(
      'inject', 'qing.albatross', '--plugin', str(dex),
      '--plugin-class', 'demo.TinyPlugin', '--reload', '--dry-run', '--json',
    )
    self.assertEqual(0, code, stderr)
    self.assertTrue(json.loads(stdout)['reload'])

  def test_inject_reload_requires_plugin(self):
    code, stdout, stderr = self.run_main('inject', 'qing.albatross', '--reload', '--dry-run')
    self.assertEqual(1, code)
    self.assertIn('--reload requires --plugin', stderr)

  def test_inject_reload_rejected_with_launch_mode(self):
    dex = self.tmp / 'plugin.dex'
    dex.write_bytes(b'dex\n035\x00Ldemo/TinyPlugin;\x00')
    code, stdout, stderr = self.run_main(
      'inject', 'qing.albatross', '--plugin', str(dex),
      '--plugin-class', 'demo.TinyPlugin', '--mode', 'launch', '--reload', '--dry-run',
    )
    self.assertEqual(1, code)
    self.assertIn('--reload only applies to --mode attach', stderr)

  def test_inject_dry_run_uses_sidecar_plugin_class(self):
    dex = self.tmp / 'plugin.dex'
    dex.write_bytes(b'dex\n035\x00Ldemo/TinyPlugin;\x00')
    Path(str(dex) + '.json').write_text(
      json.dumps({'plugin_classes': ['demo.TinyPlugin'], 'plugin_class': 'demo.TinyPlugin'}),
      encoding='utf-8',
    )
    code, stdout, stderr = self.run_main(
      'inject', 'qing.albatross', '--plugin', str(dex), '--dry-run', '--json',
    )
    self.assertEqual(0, code, stderr)
    plan = json.loads(stdout)
    self.assertEqual('demo.TinyPlugin', plan['plugin_class'])
    self.assertEqual('sidecar', plan['plugin_class_source'])
    self.assertEqual('found', plan['class_check'])

  def test_inject_dry_run_without_class_or_sidecar_points_to_build_plugin(self):
    dex = self.tmp / 'plugin.dex'
    dex.write_bytes(b'dex\n035\x00Ldemo/TinyPlugin;\x00')
    code, stdout, stderr = self.run_main(
      'inject', 'qing.albatross', '--plugin', str(dex), '--dry-run', '--json',
    )
    self.assertEqual(1, code)
    self.assertIn('build-plugin', stderr)

  def test_inject_dry_run_agent_only(self):
    code, stdout, stderr = self.run_main(
      'inject', 'qing.albatross', '--dry-run', '--json',
    )
    self.assertEqual(0, code, stderr)
    plan = json.loads(stdout)
    self.assertTrue(plan['agent_only'])
    self.assertIsNone(plan['plugin'])
    self.assertIsNone(plan['plugin_class'])
    self.assertEqual('unknown', plan['class_check'])

  def test_inject_rejects_plugin_class_without_plugin(self):
    code, stdout, stderr = self.run_main(
      'inject', 'qing.albatross', '--plugin-class', 'demo.TinyPlugin', '--dry-run',
    )
    self.assertEqual(1, code)
    self.assertIn('requires --plugin', stderr)

  def test_inject_runs_console_commands_after_agent_only_attach(self):
    from unittest import mock

    device = mock.Mock()
    result = {
      'ok': True, 'pids': [123], 'mode': 'attach', 'target': 'qing.albatross',
      'plugin': None, 'plugin_class': None, 'agent_only': True, 'device': 'fake',
    }
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy') as destroy, \
        mock.patch('albatross.plugin_inject.inject_plugin', return_value=result), \
        mock.patch('albatross.rpc_console.connect_and_run_device', return_value=0) as run:
      code, stdout, stderr = self.run_main(
        'inject', 'qing.albatross', '-s', 'fake', '--command', 'rpc getuid',
      )
    self.assertEqual(0, code, stderr)
    self.assertIn('app_agent', stdout)
    run.assert_called_once()
    _, kwargs = run.call_args
    self.assertEqual('qing.albatross', kwargs['target'])
    self.assertIsNone(kwargs['pid'])
    self.assertEqual(['rpc getuid'], kwargs['commands'])
    destroy.assert_called_once()

  def test_inject_launch_console_has_no_pid(self):
    from unittest import mock

    device = mock.Mock()
    result = {
      'ok': True, 'pids': [], 'mode': 'launch', 'target': 'qing.albatross',
      'plugin': None, 'plugin_class': None, 'agent_only': True, 'device': 'fake',
    }
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.plugin_inject.inject_plugin', return_value=result), \
        mock.patch('albatross.rpc_console.connect_and_run_device', return_value=0) as run:
      code, stdout, stderr = self.run_main(
        'inject', 'qing.albatross', '--mode', 'launch', '-s', 'fake', '--command', 'info',
      )
    self.assertEqual(0, code, stderr)
    _, kwargs = run.call_args
    self.assertEqual('qing.albatross', kwargs['target'])
    self.assertIsNone(kwargs['pid'])

  def test_inject_without_tty_or_command_skips_console(self):
    from unittest import mock

    device = mock.Mock()
    result = {
      'ok': True, 'pids': [123], 'mode': 'attach', 'target': 'qing.albatross',
      'plugin': None, 'plugin_class': None, 'agent_only': True, 'device': 'fake',
    }
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.plugin_inject.inject_plugin', return_value=result), \
        mock.patch('albatross.rpc_console.connect_and_run_device') as run, \
        mock.patch('sys.stdin', io.StringIO('')):
      code, stdout, stderr = self.run_main('inject', 'qing.albatross', '-s', 'fake')
    self.assertEqual(0, code, stderr)
    run.assert_not_called()

  def test_inject_piped_stdin_runs_console(self):
    from unittest import mock

    device = mock.Mock()
    result = {
      'ok': True, 'pids': [123], 'mode': 'attach', 'target': 'qing.albatross',
      'plugin': None, 'plugin_class': None, 'agent_only': True, 'device': 'fake',
    }
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.plugin_inject.inject_plugin', return_value=result), \
        mock.patch('albatross.rpc_console.connect_and_run_device', return_value=0) as run, \
        mock.patch('sys.stdin', io.StringIO('rpc getuid\nmethods getu\n')):
      code, stdout, stderr = self.run_main('inject', 'qing.albatross', '-s', 'fake')
    self.assertEqual(0, code, stderr)
    _, kwargs = run.call_args
    self.assertEqual(['rpc getuid', 'methods getu'], kwargs['commands'])
    self.assertFalse(kwargs['interactive'])

  def test_inject_command_file(self):
    from unittest import mock

    commands = self.tmp / 'commands.txt'
    commands.write_text('info\nrpc getuid\n', encoding='utf-8')
    device = mock.Mock()
    result = {
      'ok': True, 'pids': [123], 'mode': 'attach', 'target': 'qing.albatross',
      'plugin': None, 'plugin_class': None, 'agent_only': True, 'device': 'fake',
    }
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.plugin_inject.inject_plugin', return_value=result), \
        mock.patch('albatross.rpc_console.connect_and_run_device', return_value=0) as run:
      code, stdout, stderr = self.run_main(
        'inject', 'qing.albatross', '-s', 'fake', '--command-file', str(commands),
      )
    self.assertEqual(0, code, stderr)
    _, kwargs = run.call_args
    self.assertEqual(['info', 'rpc getuid'], kwargs['commands'])

  def test_rpc_connects_and_runs_commands(self):
    from unittest import mock

    device = mock.Mock()
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy') as destroy, \
        mock.patch('albatross.rpc_console.connect_and_run_device', return_value=0) as run:
      code, stdout, stderr = self.run_main(
        'rpc', 'qing.albatross', '-s', 'fake', '-c', 'rpc getuid', '--json',
      )
    self.assertEqual(0, code, stderr)
    _, kwargs = run.call_args
    self.assertEqual('qing.albatross', kwargs['target'])
    self.assertIsNone(kwargs['pid'])
    self.assertEqual(['rpc getuid'], kwargs['commands'])
    self.assertFalse(kwargs['interactive'])
    self.assertTrue(kwargs['json_output'])
    destroy.assert_called_once()

  def test_rpc_connect_only(self):
    from unittest import mock

    device = mock.Mock()
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.rpc_console.connect_and_run_device', return_value=0) as run, \
        mock.patch('sys.stdin', io.StringIO('')):
      code, stdout, stderr = self.run_main('rpc', 'qing.albatross', '-s', 'fake')
    self.assertEqual(0, code, stderr)
    _, kwargs = run.call_args
    self.assertIsNone(kwargs['commands'])
    self.assertFalse(kwargs['interactive'])

  def test_rpc_piped_commands_with_pid(self):
    from unittest import mock

    device = mock.Mock()
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.rpc_console.connect_and_run_device', return_value=0) as run, \
        mock.patch('sys.stdin', io.StringIO('ping\n')):
      code, stdout, stderr = self.run_main('rpc', '--pid', '123', '-s', 'fake')
    self.assertEqual(0, code, stderr)
    _, kwargs = run.call_args
    self.assertEqual(123, kwargs['pid'])
    self.assertEqual(['ping'], kwargs['commands'])

  def test_rpc_requires_target_or_pid(self):
    code, stdout, stderr = self.run_main('rpc', '-s', 'fake')
    self.assertEqual(2, code)
    self.assertIn('target package or --pid', stderr)

  def test_rpc_transcript_captures_output_and_errors(self):
    from unittest import mock

    device = mock.Mock()
    transcript = self.tmp / 'console.log'

    def fake_connect(dev, **kwargs):
      kwargs['output_stream'].write('hello\n')
      kwargs['error_stream'].write('oops\n')
      return 0

    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.rpc_console.connect_and_run_device', side_effect=fake_connect):
      code, stdout, stderr = self.run_main(
        'rpc', 'qing.albatross', '-s', 'fake', '-c', 'info',
        '--transcript', str(transcript),
      )
    self.assertEqual(0, code, stderr)
    self.assertIn('hello', stdout)
    self.assertIn('oops', stderr)
    text = transcript.read_text(encoding='utf-8')
    self.assertIn('hello', text)
    self.assertIn('oops', text)

  def test_rpc_inject_if_needed_injects_then_connects(self):
    from unittest import mock

    device = mock.Mock()
    device.serial_no = 'fake'
    device.get_package_uid.return_value = 10123
    device.client.uid_processes.return_value = [{'pid': 123, 'name': 'demo', 'is_java': 1}]
    device.shell.return_value = 'qing.albatross\x00'
    device.client.get_address.return_value = ''
    injected = {'ok': True, 'pids': [123], 'target': 'qing.albatross',
                'mode': 'attach', 'device': 'fake'}
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.plugin_inject.inject_plugin', return_value=injected) as inject, \
        mock.patch('albatross.rpc_console.connect_and_run_device', return_value=0) as run:
      code, stdout, stderr = self.run_main(
        'rpc', 'qing.albatross', '-s', 'fake', '--inject-if-needed', '--json',
        '-c', 'ping',
      )
    self.assertEqual(0, code, stderr)
    inject.assert_called_once()
    options = inject.call_args[0][1]
    self.assertIsNone(options.plugin_dex)
    self.assertIsNone(options.plugin_class)
    run.assert_called_once()
    event = json.loads(stdout.splitlines()[0])
    self.assertEqual('inject', event['command'])
    self.assertTrue(event['ok'])

  def test_rpc_inject_if_needed_skips_when_already_injected(self):
    from unittest import mock

    device = mock.Mock()
    device.serial_no = 'fake'
    device.get_package_uid.return_value = 10123
    device.client.uid_processes.return_value = [{'pid': 123, 'name': 'demo', 'is_java': 1}]
    device.shell.return_value = 'qing.albatross\x00'
    device.client.get_address.return_value = 'albatross_123'
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.plugin_inject.inject_plugin') as inject, \
        mock.patch('albatross.rpc_console.connect_and_run_device', return_value=0):
      code, stdout, stderr = self.run_main(
        'rpc', 'qing.albatross', '-s', 'fake', '--inject-if-needed', '-c', 'ping',
      )
    self.assertEqual(0, code, stderr)
    inject.assert_not_called()

  def test_rpc_inject_if_needed_reports_no_process(self):
    from unittest import mock

    device = mock.Mock()
    device.serial_no = 'fake'
    device.get_package_uid.return_value = 10123
    device.client.uid_processes.return_value = []
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.plugin_inject.inject_plugin') as inject, \
        mock.patch('albatross.rpc_console.connect_and_run_device') as run:
      code, stdout, stderr = self.run_main(
        'rpc', 'qing.albatross', '-s', 'fake', '--inject-if-needed', '-c', 'ping',
      )
    self.assertEqual(4, code)
    self.assertIn('no running Java process', stderr)
    inject.assert_not_called()
    run.assert_not_called()

  def test_rpc_list_processes_json(self):
    from unittest import mock

    device = mock.Mock()
    device.serial_no = 'fake'
    device.get_package_uid.return_value = 10123
    device.client.uid_processes.return_value = [
      {'pid': 1, 'name': 'truncated', 'is_java': 1},
      {'pid': 2, 'name': 'truncated', 'is_java': 1},
    ]
    device.shell.side_effect = lambda cmd, *a, **k: (
      'pkg:remote\x00' if '/proc/2/cmdline' in cmd else 'pkg\x00')
    device.client.get_address.side_effect = lambda pid: 'albatross_1' if pid == 1 else ''
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.rpc_console.connect_and_run_device') as run:
      code, stdout, stderr = self.run_main(
        'rpc', 'pkg', '-s', 'fake', '--list-processes', '--json',
      )
    self.assertEqual(0, code, stderr)
    run.assert_not_called()
    event = json.loads(stdout)
    self.assertEqual('processes', event['command'])
    self.assertEqual('fake', event['serial'])
    self.assertEqual(2, event['count'])
    self.assertEqual(['pkg', 'pkg:remote'], [item['name'] for item in event['processes']])
    self.assertTrue(event['processes'][0]['injected'])

  def test_rpc_ambiguous_process_reports_candidates(self):
    from unittest import mock

    device = mock.Mock()
    device.serial_no = 'fake'
    device.get_package_uid.return_value = 10123
    device.client.uid_processes.return_value = [
      {'pid': 1, 'name': 'truncated', 'is_java': 1},
      {'pid': 2, 'name': 'truncated', 'is_java': 1},
    ]
    device.shell.side_effect = lambda cmd, *a, **k: (
      'pkg:remote\x00' if '/proc/2/cmdline' in cmd else 'pkg:worker\x00')
    device.client.get_address.return_value = 'albatross_x'
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.rpc_console.AppClient') as app_client:
      code, stdout, stderr = self.run_main(
        'rpc', 'pkg', '-s', 'fake', '--json', '-c', 'ping',
      )
    self.assertEqual(2, code, stderr)
    app_client.assert_not_called()
    event = json.loads(stdout.splitlines()[-1])
    self.assertFalse(event['ok'])
    self.assertEqual('ambiguous_process', event['code'])
    self.assertEqual(2, len(event['processes']))

  def test_rpc_process_spec_is_passed_to_console(self):
    from unittest import mock

    device = mock.Mock()
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.rpc_console.connect_and_run_device', return_value=0) as run:
      code, stdout, stderr = self.run_main(
        'rpc', 'pkg', '-s', 'fake', '--process', 'pkg:remote', '-c', 'ping',
      )
    self.assertEqual(0, code, stderr)
    _, kwargs = run.call_args
    self.assertEqual('pkg:remote', kwargs['process'])
    self.assertFalse(kwargs['first'])

  def test_inject_process_spec_injects_only_selected_pid(self):
    from unittest import mock

    device = mock.Mock()
    device.serial_no = 'fake'
    device.get_package_uid.return_value = 10123
    device.client.uid_processes.return_value = [
      {'pid': 1, 'name': 'truncated', 'is_java': 1},
      {'pid': 2, 'name': 'truncated', 'is_java': 1},
    ]
    device.shell.side_effect = lambda cmd, *a, **k: (
      'pkg:remote\x00' if '/proc/2/cmdline' in cmd else 'pkg\x00')
    device.client.get_address.return_value = 'albatross_1'
    result = {'ok': True, 'pids': [2], 'mode': 'attach', 'target': 'pkg',
              'plugin': None, 'plugin_class': None, 'agent_only': True, 'device': 'fake'}
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.plugin_inject.inject_plugin', return_value=result) as inject:
      code, stdout, stderr = self.run_main(
        'inject', 'pkg', '-s', 'fake', '--process', 'pkg:remote', '--no-interactive',
      )
    self.assertEqual(0, code, stderr)
    options = inject.call_args[0][1]
    self.assertEqual(2, options.pid)

  def test_json_usage_error(self):
    code, stdout, stderr = self.run_main('rpc', 'pkg', '--json', '--no-such-option')
    self.assertEqual(2, code)
    event = json.loads(stdout)
    self.assertFalse(event['ok'])
    self.assertEqual('usage', event['code'])
    self.assertIn('unrecognized arguments', event['error'])

  def test_rpc_lock_picks_device_and_releases(self):
    from unittest import mock

    log = self.tmp / 'lock.log'
    script = self.tmp / 'device_lock.sh'
    script.write_text('#!/bin/sh\n'
                      f'echo "$@" >> "{log}"\n'
                      'case "$1" in pick) echo emulator-9999 ;; esac\n'
                      'exit 0\n', encoding='utf-8')
    script.chmod(0o755)
    device = mock.Mock()
    with mock.patch.dict(os.environ, {'ALBATROSS_DEVICE_LOCK': str(script)}), \
        mock.patch('albatross.get_device', return_value=device) as get_device, \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.rpc_console.connect_and_run_device', return_value=0):
      code, stdout, stderr = self.run_main(
        'rpc', 'pkg', '--lock', '--no-interactive',
      )
    self.assertEqual(0, code, stderr)
    get_device.assert_called_once_with('emulator-9999')
    calls = log.read_text()
    self.assertIn('pick', calls)
    self.assertIn('release emulator-9999', calls)

  def test_rpc_lock_missing_script_is_usage_error(self):
    from unittest import mock

    with mock.patch.dict(os.environ, {'ALBATROSS_DEVICE_LOCK': str(self.tmp / 'missing.sh')}):
      code, stdout, stderr = self.run_main('rpc', 'pkg', '--lock', '--no-interactive')
    self.assertEqual(2, code)
    self.assertIn('device lock script not found', stderr)

  def test_completion_script(self):
    code, stdout, stderr = self.run_main('completion', 'bash')
    self.assertEqual(0, code, stderr)
    self.assertIn('complete -F _albatross albatross', stdout)

  def test_inject_json_includes_attach_failures(self):
    from unittest import mock

    from albatross.exceptions import AttachFailed

    device = mock.Mock()
    failure = {'pid': 123, 'stage': 'load_plugin', 'result': 'DEX_INIT_FAIL',
               'detail': 'demo.Plugin', 'hint': 'check logs'}
    with mock.patch('albatross.get_device', return_value=device), \
        mock.patch('albatross.destroy'), \
        mock.patch('albatross.plugin_inject.inject_plugin',
                   side_effect=AttachFailed('attach', 'pkg', [failure])):
      code, stdout, stderr = self.run_main(
        'inject', 'pkg', '-s', 'fake', '--json', '--no-interactive',
      )
    self.assertEqual(1, code)
    event = json.loads(stdout)
    self.assertFalse(event['ok'])
    self.assertEqual([failure], event['failures'])
    self.assertIn('全部失败', stderr)

  def test_inject_json_error_event(self):
    dex = self.tmp / 'plugin.dex'
    dex.write_bytes(b'dex\n035\x00Ldemo/TinyPlugin;\x00')
    code, stdout, stderr = self.run_main(
      'inject', 'qing.albatross', '--plugin', str(dex),
      '--plugin-class', 'demo.Missing', '--dry-run', '--json',
    )
    self.assertEqual(1, code)
    event = json.loads(stdout)
    self.assertFalse(event['ok'])
    self.assertEqual('inject', event['command'])
    self.assertIn('not found', event['error'])
    self.assertIn('not found', stderr)

  def test_inject_rejects_unknown_class(self):
    dex = self.tmp / 'plugin.dex'
    dex.write_bytes(b'dex\n035\x00Ldemo/TinyPlugin;\x00')
    code, stdout, stderr = self.run_main(
      'inject', 'qing.albatross', '--plugin', str(dex),
      '--plugin-class', 'demo.Missing', '--dry-run',
    )
    self.assertEqual(1, code)
    self.assertIn('not found', stderr)


class NamespaceMapCliTest(CliTest):
  """`namespace map` 是堆栈反查入口，不能对错包/非框架类给出静默错误映射。"""

  def test_encode_decode_framework_class(self):
    from albatross import class_map
    namespace = 'zz1.qq2'
    mapped = class_map.map_framework_fqcn(namespace, 'qing.albatross.core.Albatross')
    proc = self.run_cli('namespace', 'map', '--namespace', namespace,
                        '--decode', mapped)
    self.assertEqual(0, proc.returncode, proc.stderr)
    self.assertIn('qing.albatross.core.Albatross', proc.stdout)
    proc = self.run_cli('namespace', 'map', '--namespace', namespace,
                        '--encode', 'qing.albatross.core.Albatross')
    self.assertEqual(0, proc.returncode, proc.stderr)
    self.assertIn(mapped, proc.stdout)

  def test_decode_rejects_wrong_package(self):
    proc = self.run_cli('namespace', 'map', '--namespace', 'zz1.qq2',
                        '--decode', 'zz1.qq2.wrongpkg.T4c5cb40c5')
    self.assertEqual(1, proc.returncode)
    self.assertIn('not found', proc.stderr)

  def test_decode_simple_name_is_allowed(self):
    from albatross import class_map
    mapped = class_map.map_framework_fqcn('zz1.qq2', 'qing.albatross.core.Albatross')
    simple = mapped.rsplit('.', 1)[-1]
    proc = self.run_cli('namespace', 'map', '--namespace', 'zz1.qq2',
                        '--decode', simple)
    self.assertEqual(0, proc.returncode, proc.stderr)
    self.assertIn('qing.albatross.core.Albatross', proc.stdout)

  def test_encode_rejects_non_framework_canonical_class(self):
    proc = self.run_cli('namespace', 'map', '--namespace', 'zz1.qq2',
                        '--encode', 'qing.albatross.plugin.app.DemoPlugin')
    self.assertEqual(1, proc.returncode)
    self.assertIn('not a framework class', proc.stderr)

  def test_encode_and_decode_are_mutually_exclusive(self):
    proc = self.run_cli('namespace', 'map', '--namespace', 'zz1.qq2',
                        '--encode', 'qing.albatross.core.Albatross',
                        '--decode', 'zz1.qq2.d6gpia.T4c5cb40c5')
    self.assertNotEqual(0, proc.returncode)


if __name__ == '__main__':
  unittest.main()
