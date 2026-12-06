#!/usr/bin/env python3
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
"""Build a self-contained albatross-server wheel with one command.

Examples:
  python3 script/build_wheel.py
  python3 script/build_wheel.py --resource resource_v4.0_20261020.zip
  python3 script/build_wheel.py --slim --no-install-test
  python3 script/build_wheel.py --resource ~/release/resource --out ~/wheels

By default the script:
  1. validates the Android payload (ELF class/machine per ABI, dex magic),
  2. runs the offline unit tests,
  3. stages the package + payload in build/, builds a wheel, verifies its
     contents and metadata,
  4. installs the wheel into a throw-away venv and runs `albatross
     doctor --no-adb` from a clean environment (proves pip-install usability).

Only setuptools/wheel are required; no network access is used.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = ROOT / 'albatross-python' / 'albatross'
VERSION_FILE = ROOT / 'VERSION'
DEFAULT_RESOURCE_DIR = ROOT / 'resource'
BUILD_ROOT = ROOT / 'build'

sys.path.insert(0, str(ROOT / 'script'))
import build_info as build_provenance  # noqa: E402

PACKAGE_FILES = (
  'albatross/__init__.py',
  'albatross/__main__.py',
  'albatross/build_info.py',
  'albatross/_build_info.json',
  'albatross/albatross_client.py',
  'albatross/app_client.py',
  'albatross/cli.py',
  'albatross/common.py',
  'albatross/exceptions.py',
  'albatross/inject_client.py',
  'albatross/plugin.py',
  'albatross/plugin_builder.py',
  'albatross/plugin_bundle.py',
  'albatross/plugin_inject.py',
  'albatross/plugin_repo.py',
  'albatross/plugin_source.py',
  'albatross/plugin_store.py',
  'albatross/processes.py',
  'albatross/devicelock.py',
  'albatross/resources.py',
  'albatross/rpc_client.py',
  'albatross/rpc_common.py',
  'albatross/rpc_console.py',
  'albatross/system_server_client.py',
  'albatross/wrapper.py',
  'albatross/cmodule_check.py',
  'albatross/albatross_config.toml',
)
COPY_FILES = ('pyproject.toml', 'setup.py', 'README.md', 'LICENSE', 'VERSION')


def log(message: str) -> None:
  print(f'[build_wheel] {message}', flush=True)


def fail(message: str) -> None:
  print(f'[build_wheel] error: {message}', file=sys.stderr, flush=True)
  raise SystemExit(1)


def load_resource_tools():
  path = PACKAGE_DIR / 'resources.py'
  spec = importlib.util.spec_from_file_location('_albatross_build_resources', path)
  module = importlib.util.module_from_spec(spec)
  # dataclasses resolves annotations via sys.modules[cls.__module__]; register
  # the module before executing it.
  sys.modules[spec.name] = module
  spec.loader.exec_module(module)
  return module


def load_payload_check():
  path = ROOT / 'script' / 'check_payload_sync.py'
  spec = importlib.util.spec_from_file_location('_albatross_payload_check', path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def read_version() -> str:
  version = VERSION_FILE.read_text(encoding='utf-8').strip()
  init_text = (PACKAGE_DIR / '__init__.py').read_text(encoding='utf-8')
  match = re.search(r'^__version__\s*=\s*[\'"]([^\'"]+)[\'"]', init_text, re.MULTILINE)
  if not match:
    fail(f'cannot find __version__ in {PACKAGE_DIR / "__init__.py"}')
  if match.group(1) != version:
    fail(f'version mismatch: VERSION={version!r} but albatross.__version__={match.group(1)!r}')
  return version


def normalize_resource_root(path: Path) -> Path:
  """Accept either a resource/ directory or a release zip root containing one."""
  if (path / 'jniLibs').is_dir():
    return path
  nested = path / 'resource'
  if (nested / 'jniLibs').is_dir():
    return nested
  for child in sorted(path.iterdir()):
    if child.is_dir() and (child / 'jniLibs').is_dir():
      return child
  return path


def safe_extract(zip_path: Path, destination: Path) -> None:
  destination = destination.resolve()
  with zipfile.ZipFile(zip_path) as archive:
    for member in archive.infolist():
      target = (destination / member.filename).resolve()
      if destination != target and destination not in target.parents:
        fail(f'refusing to extract {member.filename!r} outside {destination}')
      if member.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        continue
      target.parent.mkdir(parents=True, exist_ok=True)
      with archive.open(member) as source, open(target, 'wb') as output:
        shutil.copyfileobj(source, output)


class ResourceSource:
  def __init__(self, path: Path):
    self._temp = None
    if path.is_dir():
      self.root = normalize_resource_root(path)
    elif path.is_file() and zipfile.is_zipfile(path):
      self._temp = tempfile.TemporaryDirectory(prefix='albatross-resource-', dir=str(BUILD_ROOT))
      safe_extract(path, Path(self._temp.name))
      self.root = normalize_resource_root(Path(self._temp.name))
    else:
      fail(f'resource path not found or not a directory/zip: {path}')

  def close(self) -> None:
    if self._temp is not None:
      self._temp.cleanup()
      self._temp = None


def run(cmd, cwd=None, env=None) -> int:
  log('$ ' + ' '.join(str(part) for part in cmd))
  return subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env).returncode


def unittest_env() -> dict:
  env = dict(os.environ)
  env.pop('ALBATROSS_CONFIG', None)
  env.pop('ALBATROSS_RESOURCE_DIR', None)
  env.pop('ALBATROSS_WHEEL', None)
  env.pop('ALBATROSS_WHEEL_INSTALL_TEST', None)
  env['PYTHONPATH'] = str(ROOT / 'albatross-python')
  return env


def run_unit_tests(python: str, verbose: bool) -> None:
  cmd = [python, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.']
  if verbose:
    cmd.append('-v')
  if run(cmd, cwd=ROOT, env=unittest_env()) != 0:
    fail('unit tests failed')


def stage_project(stage: Path, resource: ResourceSource | None, tools,
                  build_metadata: dict | None = None,
                  version_override: str | None = None) -> list[str]:
  project = stage / 'project'
  project.mkdir(parents=True)
  for name in COPY_FILES:
    source = ROOT / name
    if not source.is_file():
      fail(f'missing build input: {source}')
    shutil.copy2(source, project / name)
  script_dest = project / 'script'
  script_dest.mkdir(parents=True, exist_ok=True)
  shutil.copy2(ROOT / 'script' / 'build_info.py', script_dest / 'build_info.py')

  package_dest = project / 'albatross-python' / 'albatross'
  ignore = shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo', 'albatross_config_local.toml', tools.BUNDLED_DIR_NAME)
  shutil.copytree(PACKAGE_DIR, package_dest, ignore=ignore)
  if version_override:
    _rewrite_staged_version(project, version_override)
  if build_metadata is not None:
    build_provenance.write_json(package_dest / '_build_info.json', build_metadata)

  payload = []
  if resource is not None:
    bundled = package_dest / tools.BUNDLED_DIR_NAME
    for relative in tools.iter_payload_files(resource.root):
      target = bundled / relative
      target.parent.mkdir(parents=True, exist_ok=True)
      shutil.copy2(resource.root / relative, target)
      payload.append(relative.as_posix())
  # CModule 虚拟头（albatross cmodule lint 用）: 与 Android 载荷相互独立, slim 也打。
  # 来源是 resource/cmodule_headers/（开源仓没有框架树, 这份是随 resource/ 同步
  # 过去的产物）, 缺目录只在 lint 时报环境错误, 不拦 wheel 构建。
  headers_src = ROOT / 'resource' / 'cmodule_headers'
  if headers_src.is_dir():
    headers_dest = package_dest / '_cmodule_headers'
    for current, _dirs, names in os.walk(headers_src):
      for name in names:
        source = Path(current) / name
        target = headers_dest / source.relative_to(headers_src)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
  return payload


def _rewrite_staged_version(project: Path, version: str) -> None:
  init_path = project / 'albatross-python' / 'albatross' / '__init__.py'
  text = init_path.read_text(encoding='utf-8')
  updated, count = re.subn(
    r'^__version__\s*=\s*[\'"][^\'"]*[\'"]',
    f'__version__ = "{version}"',
    text, count=1, flags=re.MULTILINE,
  )
  if count != 1:
    fail(f'cannot rewrite __version__ in {init_path}')
  init_path.write_text(updated, encoding='utf-8')
  version_file = project / 'VERSION'
  if version_file.is_file():
    version_file.write_text(version + '\n', encoding='utf-8')


def build_wheel(python: str, project: Path, out_dir: Path) -> Path:
  out_dir.mkdir(parents=True, exist_ok=True)
  cmd = [
    python, '-m', 'pip', 'wheel', '--no-index', '--no-deps', '--no-build-isolation',
    '--wheel-dir', str(out_dir), str(project),
  ]
  if run(cmd, cwd=project) != 0:
    log('pip wheel failed; falling back to setuptools.build_meta')
    code = (
      'import setuptools.build_meta as b, sys\n'
      'print(b.build_wheel(sys.argv[1]))\n'
    )
    if run([python, '-c', code, str(out_dir)], cwd=project) != 0:
      fail('wheel build failed')
  wheels = sorted(out_dir.glob('*.whl'))
  if len(wheels) != 1:
    fail(f'expected exactly one wheel in {out_dir}, found: {[w.name for w in wheels]}')
  return wheels[0]


def verify_wheel(wheel: Path, version: str, payload: list[str]) -> None:
  log(f'verifying {wheel.name}')
  with zipfile.ZipFile(wheel) as archive:
    names = set(archive.namelist())
    missing = [name for name in PACKAGE_FILES if name not in names]
    if missing:
      fail(f'wheel is missing package files: {missing}')

    dist_info = sorted(name for name in names if name.endswith('.dist-info/METADATA'))
    if len(dist_info) != 1:
      fail(f'wheel metadata not found (dist-info entries: {dist_info})')
    metadata = archive.read(dist_info[0]).decode('utf-8', errors='replace')
    for expected in (
      'Name: albatross-server',
      f'Version: {version}',
      'Requires-Python: >=3.10',
      'Requires-Dist: toml',
      'Requires-Dist: watchdog',
    ):
      if expected not in metadata:
        fail(f'wheel metadata is missing {expected!r}')

    entry_points = [name for name in names if name.endswith('.dist-info/entry_points.txt')]
    if not entry_points:
      fail('wheel has no entry_points.txt (console script missing)')
    entry_text = archive.read(entry_points[0]).decode('utf-8', errors='replace')
    if 'albatross = albatross.cli:main' not in entry_text:
      fail('wheel console script `albatross` is not declared correctly')

    try:
      build_meta = json.loads(archive.read('albatross/_build_info.json').decode('utf-8'))
    except (KeyError, ValueError) as exc:
      fail(f'wheel has no valid albatross/_build_info.json: {exc}')
    if build_meta.get('distribution') != 'albatross-server':
      fail(f'build info distribution mismatch: {build_meta.get("distribution")!r}')
    if build_meta.get('version') != version:
      fail(f'build info version mismatch: {build_meta.get("version")!r} != {version!r}')

    if payload:
      prefix = 'albatross/_resources/'
      packaged = {name[len(prefix):] for name in names if name.startswith(prefix)}
      missing_payload = [name for name in payload if name not in packaged]
      if missing_payload:
        fail(f'wheel is missing payload files: {missing_payload}')

    headers_prefix = 'albatross/_cmodule_headers/'
    if f'{headers_prefix}manifest.json' not in names:
      fail('wheel has no bundled CModule virtual headers (albatross/_cmodule_headers/manifest.json); '
           'resource/cmodule_headers is missing or stale')

    for name in names:
      if '__pycache__' in name or name.endswith(('.pyc', '.pyo')):
        fail(f'wheel contains Python bytecode: {name}')
      if name.endswith('albatross_config_local.toml'):
        fail('wheel contains the local user config (albatross_config_local.toml)')


def copy_final_wheel(wheel: Path, out_dir: Path) -> Path:
  out_dir.mkdir(parents=True, exist_ok=True)
  target = out_dir / wheel.name
  if target.exists():
    target.unlink()
  shutil.copy2(wheel, target)
  return target


def run_wheel_tests(python: str, wheel: Path, install_test: bool, verbose: bool,
                    version: str) -> None:
  env = unittest_env()
  env['ALBATROSS_WHEEL'] = str(wheel)
  env['ALBATROSS_WHEEL_VERSION'] = version
  if install_test:
    env['ALBATROSS_WHEEL_INSTALL_TEST'] = '1'
  cmd = [python, '-m', 'unittest']
  if verbose:
    cmd.append('-v')
  cmd.append('tests.test_wheel')
  if run(cmd, cwd=ROOT, env=env) != 0:
    fail('wheel tests failed')


def parse_args(argv=None):
  parser = argparse.ArgumentParser(
    description='Build a pip-installable albatross-server wheel (payload included by default).',
    formatter_class=argparse.ArgumentDefaultsHelpFormatter,
  )
  parser.add_argument(
    '--resource', type=Path,
    default=Path(os.environ.get('ALBATROSS_RESOURCE_DIR') or DEFAULT_RESOURCE_DIR),
    help='resource directory or release .zip (default: $ALBATROSS_RESOURCE_DIR or ./resource)',
  )
  parser.add_argument('--out', type=Path, default=ROOT / 'dist', help='output directory for the wheel')
  parser.add_argument('--slim', action='store_true', help='do not bundle the Android payload')
  parser.add_argument('--allow-missing-abi', action='store_true',
                      help='accept a payload with only some ABIs (still requires one ABI)')
  parser.add_argument('--vcs-version', action='store_true',
                      help='append a PEP 440 local version with server/framework/android commits '
                           '(development builds; PyPI rejects local versions)')
  parser.add_argument('--require-clean', action='store_true',
                      help='fail when a source repository has uncommitted changes')
  parser.add_argument('--require-provenance', action='store_true',
                      help='fail unless server/framework/android commits and a resource manifest are known')
  parser.add_argument('--allow-payload-mismatch', action='store_true',
                      help='do not fail when resource files no longer match resource/build_info.json')
  parser.add_argument('--no-tests', action='store_true', help='skip the offline unit tests')
  parser.add_argument('--no-install-test', action='store_true', help='skip the clean-venv install test')
  parser.add_argument('--skip-payload-check', action='store_true',
                      help='skip the AAR/jar/native-so payload consistency assertions')
  parser.add_argument('--python', default=sys.executable, help='interpreter used to build and test')
  parser.add_argument('--keep-stage', action='store_true', help='keep the staging directory for inspection')
  parser.add_argument('-v', '--verbose', action='store_true', help='verbose test output')
  return parser.parse_args(argv)


def main(argv=None) -> int:
  args = parse_args(argv)
  BUILD_ROOT.mkdir(exist_ok=True)
  tools = load_resource_tools()
  version = read_version()
  log(f'albatross-server {version} (python {sys.version.split()[0]})')

  resource = None
  stage_dir = None
  try:
    if args.slim:
      log('slim wheel: Android payload will not be bundled')
    else:
      resource_path = args.resource.expanduser()
      if not resource_path.exists():
        hints = sorted(str(p) for p in ROOT.glob('resource_v*.zip'))
        hint = f' Available release archives: {hints}' if hints else ''
        fail(f'resource payload not found at {resource_path}.{hint} '
             'Pass --resource <dir|zip>, or use --slim.')
      resource = ResourceSource(resource_path)
      report = tools.validate_resource_dir(resource.root, require_all_abis=not args.allow_missing_abi)
      if not report.ok:
        fail(report.summary())
      if not report.abis:
        fail(f'no ABI payload found under {resource.root}')
      jar_path = Path(resource.root) / 'jar' / 'albatross.jar'
      if not jar_path.is_file():
        log('warning: resource/jar/albatross.jar is missing; installed wheels will need '
            '--framework-source/--classpath for plugin builds. Run '
            '(cd albatross-java && ./gradlew albatrossJar).')
      log(report.summary())
      if not args.skip_payload_check:
        checker = load_payload_check()
        default_dir = DEFAULT_RESOURCE_DIR.resolve()
        android_repo = ROOT.parent / 'AlbatrossAndroid'
        if args.resource.expanduser().resolve() != default_dir:
          android_repo = None
        errors, warnings = checker.check_payload(Path(resource.root), android_repo)
        for warning in warnings:
          log(f'warning: {warning}')
        if errors:
          fail('payload consistency:\n  ' + '\n  '.join(errors))
        log('payload consistency: ok')

    resource_manifest = None
    if resource is not None:
      resource_manifest = build_provenance.read_json(resource.root / build_provenance.MANIFEST_NAME)
      if resource_manifest:
        mismatches = build_provenance.verify_payload(resource.root, resource_manifest)
        if mismatches:
          message = 'resource differs from build_info.json: ' + ', '.join(mismatches[:6])
          if args.allow_payload_mismatch:
            log('warning: ' + message)
          else:
            fail(message + ' (use --allow-payload-mismatch for a development build)')
      else:
        log('warning: resource has no build_info.json; framework/android payload commits are unknown')

    build_meta = build_provenance.make_wheel_manifest(
      ROOT, version,
      resource.root if resource is not None else None,
      resource_manifest=resource_manifest,
    )
    if args.require_clean:
      dirty = [role for role in ('server', 'framework', 'android')
               if (build_meta.get(role) or {}).get('dirty')]
      if dirty:
        fail('uncommitted changes in: ' + ', '.join(dirty))
    if args.require_provenance:
      missing = [role for role in ('server', 'framework', 'android')
                 if not (build_meta.get(role) or {}).get('commit')]
      if missing:
        fail('unknown commits for: ' + ', '.join(missing))
      if resource is not None and not resource_manifest:
        fail('resource/build_info.json is missing; cannot prove payload provenance')
    wheel_version = (build_provenance.local_version(version, build_meta)
                     if args.vcs_version else version)
    build_meta['version'] = wheel_version
    build_meta['public_version'] = version
    log('build info: server={} albatross={} android={}{}{}'.format(
      (build_meta['server'].get('commit') or 'unknown'),
      (build_meta.get('framework') or {}).get('commit') or 'unknown',
      (build_meta.get('android') or {}).get('commit') or 'unknown',
      ' dirty' if any((build_meta.get(role) or {}).get('dirty')
                      for role in ('server', 'framework', 'android')) else '',
      f' version={wheel_version}' if wheel_version != version else '',
    ))

    if not args.no_tests:
      log('running offline unit tests')
      run_unit_tests(args.python, args.verbose)

    stage_dir = Path(tempfile.mkdtemp(prefix='albatross-wheel-', dir=str(BUILD_ROOT)))
    payload = stage_project(
      stage_dir, resource, tools,
      build_metadata=build_meta,
      version_override=wheel_version if wheel_version != version else None,
    )
    log(f'staged project with {len(payload)} payload file(s) in {stage_dir}')
    wheel = build_wheel(args.python, stage_dir / 'project', stage_dir / 'wheels')
    verify_wheel(wheel, wheel_version, payload)
    final = copy_final_wheel(wheel, args.out.expanduser())
    digest = hashlib.sha256(final.read_bytes()).hexdigest()
    log(f'wheel: {final}')
    log(f'size: {final.stat().st_size / (1024 * 1024):.1f} MiB  sha256: {digest}')

    if not args.no_tests:
      log('running wheel tests' + ('' if args.no_install_test else ' (includes clean-venv install)'))
      run_wheel_tests(args.python, final, install_test=not args.no_install_test,
                      verbose=args.verbose, version=wheel_version)

    log('done. Install with:')
    log(f'  {args.python} -m pip install {final}')
    log('  albatross doctor')
    return 0
  finally:
    if resource is not None:
      resource.close()
    if stage_dir is not None and stage_dir.exists() and not args.keep_stage:
      shutil.rmtree(stage_dir, ignore_errors=True)
    elif stage_dir is not None and args.keep_stage:
      log(f'kept staging directory: {stage_dir}')


if __name__ == '__main__':
  try:
    sys.exit(main())
  except KeyboardInterrupt:
    raise SystemExit(130)
