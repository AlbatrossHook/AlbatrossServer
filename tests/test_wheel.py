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
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import albatross
from albatross import resources
from tests.env_helpers import pythonpath
from tests.payload_helpers import make_payload

REPO = Path(__file__).resolve().parents[1]
VERSION = os.environ.get('ALBATROSS_WHEEL_VERSION') or albatross.__version__
COPY_IGNORE = shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo', 'albatross_config_local.toml', '_resources')
PAYLOAD_PREFIX = 'albatross/_resources/'


def wheel_from_environment() -> Path:
  value = os.environ.get('ALBATROSS_WHEEL')
  if not value:
    raise unittest.SkipTest('ALBATROSS_WHEEL is not set (run script/build_wheel.py)')
  path = Path(value)
  if not path.is_file():
    raise AssertionError(f'ALBATROSS_WHEEL does not exist: {path}')
  return path


def venv_python(venv: Path) -> Path:
  return venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def venv_bin(venv: Path) -> Path:
  return venv / ('Scripts' if os.name == 'nt' else 'bin')


def venv_site_packages(venv: Path):
  for pattern in ('lib/python*/site-packages', 'Lib/site-packages'):
    for path in venv.glob(pattern):
      if path.is_dir():
        return path
  return None


def clean_env(home: Path, bin_dir: Path, venv: Path | None = None) -> dict:
  env = {
    'HOME': str(home),
    'USERPROFILE': str(home),
    'PATH': str(bin_dir) + os.pathsep + os.environ.get('PATH', ''),
    'LANG': os.environ.get('LANG', 'C.UTF-8'),
    'PYTHONNOUSERSITE': '1',
    'PYTHONIOENCODING': 'utf-8',
    # Dependencies (toml/watchdog) are installed in the user site on this
    # host; the isolated HOME would hide them otherwise. Skip site dirs that
    # also contain an albatross install: PYTHONPATH would shadow the wheel.
    # Put the venv site-packages first so the installed wheel wins over any
    # albatross copy in the user site; dependency dirs still come after it.
    'PYTHONPATH': os.pathsep.join(
      ([str(venv_site_packages(venv))] if venv and venv_site_packages(venv) else [])
      + pythonpath().split(os.pathsep)),
  }
  return env


IMPORT_SCRIPT = """
import json
import sys

import albatross
from albatross.common import Configuration

info = {
  'version': albatross.__version__,
  'file': albatross.__file__,
  'prefix': sys.prefix,
}
try:
  info['resource_dir'] = Configuration.resource_dir
except Exception as exc:
  info['resource_error'] = f'{type(exc).__name__}: {exc}'
print(json.dumps(info))
"""


class WheelContentTest(unittest.TestCase):

  @classmethod
  def setUpClass(cls):
    cls.wheel = wheel_from_environment()

  def test_package_files_and_metadata(self):
    with zipfile.ZipFile(self.wheel) as archive:
      names = set(archive.namelist())
      for expected in (
        'albatross/__init__.py',
        'albatross/__main__.py',
        'albatross/build_info.py',
        'albatross/_build_info.json',
        'albatross/cli.py',
        'albatross/common.py',
        'albatross/plugin_builder.py',
        'albatross/plugin_bundle.py',
        'albatross/plugin_inject.py',
        'albatross/plugin_repo.py',
        'albatross/plugin_source.py',
        'albatross/plugin_store.py',
        'albatross/resources.py',
        'albatross/albatross_config.toml',
      ):
        self.assertIn(expected, names)

      metadata_entry = next(name for name in names if name.endswith('.dist-info/METADATA'))
      metadata = archive.read(metadata_entry).decode('utf-8', errors='replace')
      self.assertIn('Name: albatross-server', metadata)
      self.assertIn(f'Version: {VERSION}', metadata)
      self.assertIn('Requires-Python: >=3.10', metadata)

      build_info = json.loads(archive.read('albatross/_build_info.json'))
      self.assertEqual('albatross-server', build_info['distribution'])
      self.assertEqual(VERSION, build_info['version'])

      entry_points = next(name for name in names if name.endswith('.dist-info/entry_points.txt'))
      text = archive.read(entry_points).decode('utf-8', errors='replace')
      self.assertIn('albatross = albatross.cli:main', text)

  def test_no_bytecode_or_local_configuration(self):
    with zipfile.ZipFile(self.wheel) as archive:
      for name in archive.namelist():
        self.assertNotIn('__pycache__', name)
        self.assertFalse(name.endswith(('.pyc', '.pyo')), name)
        self.assertFalse(name.endswith('albatross_config_local.toml'), name)

  def test_plugin_api_jar_has_support_class(self):
    entry = 'albatross/_resources/jar/albatross.jar'
    with zipfile.ZipFile(self.wheel) as archive:
      if entry not in archive.namelist():
        self.skipTest('wheel without albatross.jar')
      # 发布命名空间（resource/namespace.json 随 wheel 分发）决定 jar 里的类前缀。
      namespace = 'qing.albatross'
      manifest = PAYLOAD_PREFIX + 'namespace.json'
      if manifest in archive.namelist():
        namespace = (json.loads(archive.read(manifest).decode('utf-8')).get('namespace')
                     or namespace)
      prefix = namespace.replace('.', '/')
      with zipfile.ZipFile(io.BytesIO(archive.read(entry))) as jar:
        names = jar.namelist()
        for required in (
          f'{prefix}/agent/AlbatrossPlugin.class',
          f'{prefix}/core/Albatross.class',
          f'{prefix}/server/UnixRpcInstance.class',
        ):
          self.assertIn(required, names)
        if namespace != 'qing.albatross':
          self.assertFalse([name for name in names if name.startswith('qing/albatross/')],
                           'namespaced wheel still ships canonical classes')

  def test_aars_are_not_bundled_with_albatross_jar(self):
    entry = 'albatross/_resources/jar/albatross.jar'
    with zipfile.ZipFile(self.wheel) as archive:
      names = archive.namelist()
      if entry not in names:
        self.skipTest('wheel without albatross.jar')
      aars = [name for name in names
              if name.startswith('albatross/_resources/jar/') and name.endswith('.aar')]
      self.assertEqual([], aars, 'albatross.jar already contains the AAR classes')

  def test_bundled_payload_is_structurally_valid(self):
    with zipfile.ZipFile(self.wheel) as archive:
      payload_names = [name for name in archive.namelist() if name.startswith(PAYLOAD_PREFIX)]
      if not payload_names:
        self.skipTest('slim wheel without bundled payload')
      with tempfile.TemporaryDirectory() as tmp:
        archive.extractall(tmp)
        root = Path(tmp) / 'albatross' / resources.BUNDLED_DIR_NAME
        report = resources.validate_resource_dir(root, require_all_abis=False)
        self.assertTrue(report.ok, report.summary())
        self.assertTrue(report.abis, 'bundled payload has no ABI')
        self.assertIn('agent/app_agent.dex', {path.as_posix() for path in resources.iter_payload_files(root)})


class SourceBuildTest(unittest.TestCase):
  """Build the project from a pristine source root (exercises setup.py bundling)."""

  def setUp(self):
    self._temp = tempfile.TemporaryDirectory()
    self.addCleanup(self._temp.cleanup)
    self.tmp = Path(self._temp.name)

  def _make_project(self) -> Path:
    project = self.tmp / 'project'
    project.mkdir()
    for name in ('pyproject.toml', 'setup.py', 'README.md', 'LICENSE'):
      shutil.copy2(REPO / name, project / name)
    shutil.copytree(
      REPO / 'albatross-python' / 'albatross',
      project / 'albatross-python' / 'albatross',
      ignore=COPY_IGNORE,
    )
    make_payload(project / 'resource')
    return project

  def _build(self, project: Path, bundle: bool, resource_dir: Path | None = None) -> Path:
    wheels = project / 'wheels'
    wheels.mkdir()
    env = dict(os.environ)
    env.pop('ALBATROSS_BUNDLE_RESOURCE_DIR', None)
    env['ALBATROSS_BUNDLE_RESOURCES'] = '1' if bundle else '0'
    if resource_dir is not None:
      env['ALBATROSS_BUNDLE_RESOURCE_DIR'] = str(resource_dir)
    code = 'import setuptools.build_meta as b, sys; print(b.build_wheel(sys.argv[1]))'
    proc = subprocess.run(
      [sys.executable, '-c', code, str(wheels)],
      cwd=project, env=env, capture_output=True, text=True, timeout=300,
    )
    self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
    built = sorted(wheels.glob('*.whl'))
    self.assertEqual(1, len(built), proc.stdout + proc.stderr)
    return built[0]

  def test_source_build_bundles_resource_directory(self):
    wheel = self._build(self._make_project(), bundle=True)
    with zipfile.ZipFile(wheel) as archive:
      names = set(archive.namelist())
      for abi in resources.ABI_ORDER:
        for name in resources.ABI_FILES:
          self.assertIn(f'{PAYLOAD_PREFIX}jniLibs/{abi}/{name}', names)
      for name in resources.AGENT_FILES:
        self.assertIn(f'{PAYLOAD_PREFIX}agent/{name}', names)

  def test_source_build_can_use_external_resource_directory(self):
    project = self._make_project()
    shutil.rmtree(project / 'resource')
    external = make_payload(self.tmp / 'external-resource')
    wheel = self._build(project, bundle=True, resource_dir=external)
    with zipfile.ZipFile(wheel) as archive:
      names = set(archive.namelist())
      self.assertIn(f'{PAYLOAD_PREFIX}jniLibs/arm64-v8a/albatross_server', names)
      self.assertIn(f'{PAYLOAD_PREFIX}agent/app_agent.dex', names)

  def test_source_build_can_skip_bundling(self):
    wheel = self._build(self._make_project(), bundle=False)
    with zipfile.ZipFile(wheel) as archive:
      names = archive.namelist()
      self.assertFalse(any(name.startswith(PAYLOAD_PREFIX) for name in names))

  def test_source_build_ships_cmodule_headers_without_payload(self):
    # CModule 虚拟头与 Android 载荷相互独立：--slim / ALBATROSS_BUNDLE_RESOURCES=0
    # 的 wheel 也必须带 manifest.json，否则 `albatross cmodule lint` 直接报环境错误
    # （setup.py 曾在"没有载荷"分支提前 return，把这段拷贝跳掉）。
    project = self._make_project()
    headers = project / 'albatross-python' / 'albatross' / '_cmodule_headers'
    (headers / 'common').mkdir(parents=True)
    (headers / 'manifest.json').write_text('{"files": []}', encoding='utf-8')
    (headers / 'common' / 'albatross.h').write_text('/* fake */\n', encoding='utf-8')
    wheel = self._build(project, bundle=False)
    with zipfile.ZipFile(wheel) as archive:
      names = archive.namelist()
      self.assertIn('albatross/_cmodule_headers/manifest.json', names)
      self.assertIn('albatross/_cmodule_headers/common/albatross.h', names)
      self.assertFalse(any(name.startswith(PAYLOAD_PREFIX) for name in names))


@unittest.skipUnless(
  os.environ.get('ALBATROSS_WHEEL') and os.environ.get('ALBATROSS_WHEEL_INSTALL_TEST'),
  'clean-venv install test is opt-in (script/build_wheel.py enables it)',
)
class WheelInstallTest(unittest.TestCase):

  def test_pip_install_in_clean_venv(self):
    wheel = wheel_from_environment()
    with zipfile.ZipFile(wheel) as archive:
      bundled = any(name.startswith(PAYLOAD_PREFIX) for name in archive.namelist())

    with tempfile.TemporaryDirectory() as tmp:
      tmp = Path(tmp)
      home = tmp / 'home'
      home.mkdir()
      venv = tmp / 'venv'
      subprocess.run(
        [sys.executable, '-m', 'venv', '--system-site-packages', str(venv)],
        check=True, capture_output=True, text=True, timeout=300,
      )
      python = venv_python(venv)
      bin_dir = venv_bin(venv)
      env = clean_env(home, bin_dir, venv)

      install = subprocess.run(
        [
          str(python), '-m', 'pip', 'install', '--no-index', '--no-deps',
          '--force-reinstall', '--disable-pip-version-check', str(wheel),
        ],
        cwd=tmp, env=env, capture_output=True, text=True, timeout=300,
      )
      self.assertEqual(0, install.returncode, install.stdout + install.stderr)

      cwd = tmp / 'cwd'
      cwd.mkdir()
      proc = subprocess.run(
        [str(python), '-c', IMPORT_SCRIPT],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=120,
      )
      self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
      info = json.loads(proc.stdout.strip().splitlines()[-1])
      self.assertEqual(VERSION, info['version'])
      self.assertIn(str(venv), info['file'])

      if bundled:
        self.assertIn('resource_dir', info, info)
        root = Path(info['resource_dir'])
        self.assertIn(str(venv), str(root))
        self.assertEqual(resources.BUNDLED_DIR_NAME, root.name)
        self.assertTrue((root / 'jniLibs').is_dir())
        for abi in resources.ABI_ORDER:
          for name in resources.ABI_FILES:
            self.assertTrue((root / 'jniLibs' / abi / name).is_file(), f'{abi}/{name}')
        for name in resources.AGENT_FILES:
          self.assertTrue((root / 'agent' / name).is_file(), name)
      else:
        self.assertIn('resource_error', info, info)
        self.assertIn('ALBATROSS_RESOURCE_DIR', info['resource_error'])

      script = bin_dir / ('albatross.exe' if os.name == 'nt' else 'albatross')
      self.assertTrue(script.is_file(), f'console script missing: {script}')
      version_proc = subprocess.run([str(script), '--version'], cwd=cwd, env=env, capture_output=True, text=True)
      self.assertEqual(0, version_proc.returncode, version_proc.stderr)
      self.assertIn(VERSION, version_proc.stdout)

      doctor = subprocess.run(
        [str(script), 'doctor', '--json', '--no-adb'],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=120,
      )
      report = json.loads(doctor.stdout)
      if bundled:
        self.assertEqual(0, doctor.returncode, report)
        self.assertTrue(report['ok'], report)
        self.assertTrue(report['resources']['ok'], report['resources'])
      else:
        self.assertEqual(1, doctor.returncode, report)
        self.assertFalse(report['ok'])
        self.assertFalse(report['resources']['ok'])
        self.assertIn('ALBATROSS_RESOURCE_DIR', report['resources']['missing'][0])


if __name__ == '__main__':
  unittest.main()
