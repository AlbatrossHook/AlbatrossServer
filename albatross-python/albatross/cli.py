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
"""``albatross`` command line: diagnose an install and manage the payload.

Installed by the wheel as the ``albatross`` console script and also
runnable as ``python -m albatross``.
"""
import argparse
import contextlib
import io
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import toml

from . import __version__
from . import resources
from .build_info import format_build_info, get_build_info, load_resource_build_info
from .common import Configuration
from .exceptions import (AlbatrossException, AttachFailed, PluginInjectionError,
                         PluginRepoError, PluginStoreError, ResourceNotFound)

MIN_PYTHON = (3, 10)


def _exc_text(exc: BaseException) -> str:
  return f'{type(exc).__name__}: {exc}'


def _json(value, **kwargs):
  """``json.dumps`` that keeps non-ASCII text readable (paths, descriptions).

  Every ``--json`` output goes through this helper so a Chinese plugin path or
  parameter is printed as UTF-8 instead of ``\\uXXXX`` escapes.
  """
  kwargs.setdefault('ensure_ascii', False)
  return json.dumps(value, **kwargs)


def _adb_shell(adb, serial, command, timeout=10):
  try:
    proc = subprocess.run([str(adb), '-s', str(serial), 'shell', command],
                          capture_output=True, text=True, timeout=timeout)
    return (proc.stdout or '').strip()
  except Exception:
    return ''


def _device_detail(adb, serial):
  sdk = _adb_shell(adb, serial, 'getprop ro.build.version.sdk')
  abi = _adb_shell(adb, serial, 'getprop ro.product.cpu.abilist') \
      or _adb_shell(adb, serial, 'getprop ro.product.cpu.abi')
  model = _adb_shell(adb, serial, 'getprop ro.product.model')
  uid = _adb_shell(adb, serial, 'id')
  root = 'uid=0' in uid
  if not root:
    root = 'uid=0' in _adb_shell(adb, serial, 'su -c id')
  return {
    'id': str(serial),
    'sdk': int(sdk) if sdk.isdigit() else None,
    'abi': abi.split(',') if abi else [],
    'model': model or None,
    'root': root,
  }


def _payload_has_plugin_support(resource_root) -> bool:
  """True when jar/albatross.jar or a fallback AAR provides AlbatrossPlugin."""
  if not resource_root:
    return False
  from . import class_map
  jar_dir = Path(resource_root) / 'jar'
  combined = jar_dir / 'albatross.jar'
  candidates = [combined] if combined.is_file() else sorted(jar_dir.glob('*.aar'))
  # 发布构建可以把包前缀整体随机化，类简单名也按命名空间映射；resource 里的
  # jar/AAR 跟着命名空间走。
  relative = (class_map.map_relative(Configuration.namespace, 'agent/AlbatrossPlugin')
              if not class_map.is_canonical(Configuration.namespace)
              else 'agent/AlbatrossPlugin')
  target = Configuration.namespace.replace('.', '/') + '/' + relative + '.class'
  for path in candidates:
    try:
      with zipfile.ZipFile(path) as archive:
        if path.suffix.lower() == '.aar':
          if 'classes.jar' not in archive.namelist():
            continue
          with zipfile.ZipFile(io.BytesIO(archive.read('classes.jar'))) as classes:
            if target in classes.namelist():
              return True
        elif target in archive.namelist():
          return True
    except (OSError, zipfile.BadZipFile):
      continue
  return False


def _doctor_build(resource_root) -> dict:
  from .plugin_builder import BuildOptions, resolve_toolchain
  report = {}
  try:
    tools = resolve_toolchain(BuildOptions(source=os.getcwd(), cwd=os.getcwd()))
    report.update({
      'ok': True,
      'javac': tools.javac,
      'd8': tools.d8,
      'android_jar': tools.android_jar,
      'android_sdk': tools.android_sdk,
    })
  except Exception as exc:
    report.update({'ok': False, 'error': _exc_text(exc)})
  report['support_class'] = _payload_has_plugin_support(resource_root)
  return report


def _doctor_report(check_adb: bool, detailed: bool = False) -> dict:
  report = {
    'version': __version__,
    'python': {
      'version': platform.python_version(),
      'executable': sys.executable,
      'ok': sys.version_info[:2] >= MIN_PYTHON,
    },
    'package': {'path': str(Path(__file__).resolve().parent)},
  }

  try:
    Configuration.config
    report['config'] = {
      'ok': True,
      'path': Configuration.config_path,
      'lib_name': Configuration.lib_name,
    }
  except Exception as exc:
    report['config'] = {'ok': False, 'error': _exc_text(exc)}

  try:
    root = Configuration.resource_dir
    report['resources'] = resources.validate_resource_dir(root).to_dict()
  except ResourceNotFound as exc:
    report['resources'] = {
      'ok': False,
      'root': None,
      'abis': [],
      'missing': [str(exc)],
      'invalid': [],
      'optional_missing': [],
    }
  except Exception as exc:
    report['resources'] = {'ok': False, 'root': None, 'error': _exc_text(exc)}

  try:
    from .injection_namespace import namespace_status
    report['namespace'] = namespace_status()
  except Exception as exc:
    report['namespace'] = {'ok': False, 'configured': None, 'payload': None,
                           'mismatch': f'namespace probe failed: {_exc_text(exc)}'}

  resource_root = report['resources'].get('root')
  report['toolchain'] = _doctor_build(resource_root)
  report['provenance'] = get_build_info()
  try:
    from .devicelock import find_lock_script
    lock_script = find_lock_script()
  except Exception:
    lock_script = None
  report['lock'] = {
    'ok': bool(lock_script),
    'path': lock_script,
    'hint': None if lock_script else
            'set ALBATROSS_DEVICE_LOCK=<repo>/script/device_lock.sh to use --lock',
  }

  if check_adb:
    adb = Configuration.adb
    report['adb'] = {'ok': bool(adb), 'path': str(adb) if adb else None}
    if adb:
      try:
        from .device import get_devices
        ids = list(get_devices())
        report['devices'] = {'ok': True, 'ids': ids}
        if detailed:
          report['devices']['details'] = [_device_detail(adb, item) for item in ids]
      except Exception as exc:
        report['devices'] = {'ok': False, 'error': _exc_text(exc)}

  checks = [report['python']['ok'], report['config'].get('ok', False),
            report['resources'].get('ok', False), report['namespace'].get('ok', False)]
  if check_adb:
    checks.append(report['adb'].get('ok', False))
  report['ok'] = all(checks)
  return report


def _print_doctor(report: dict) -> None:
  def mark(ok):
    return 'ok' if ok else 'FAIL'

  print(f"albatross {report['version']}")
  print(f"  python     {report['python']['version']} ({mark(report['python']['ok'])})")
  print(f"  package    {report['package']['path']}")

  config = report['config']
  if config.get('ok'):
    print(f"  config     {config['path']} (lib_name={config.get('lib_name')})")
  else:
    print(f"  config     {mark(False)}: {config.get('error')}")

  payload = report['resources']
  if payload.get('ok'):
    optional = payload.get('optional_missing') or []
    extra = f"; optional missing: {', '.join(optional)}" if optional else ''
    print(f"  resources  {payload['root']} (ABIs: {', '.join(payload['abis'])}{extra})")
    agent_only = payload.get('agent_only')
    if agent_only is not None:
      print(f"  agent-only {'yes' if agent_only else 'no'}"
            + ('' if agent_only else ' (rebuild resource for agent-only injection)'))
    for warning in payload.get('warnings') or []:
      print(f"  warning    {warning}")
  else:
    print(f"  resources  {mark(False)}: {payload.get('root') or '-'}")
    for item in payload.get('missing') or []:
      print(f"               missing: {item}")
    for item in payload.get('invalid') or []:
      print(f"               invalid: {item}")
    if payload.get('error'):
      print(f"               {payload['error']}")

  namespace = report.get('namespace') or {}
  if namespace.get('mismatch'):
    print(f"  namespace  {mark(False)}: {namespace['mismatch']}")
  elif namespace.get('configured'):
    print(f"  namespace  {namespace['configured']} (payload: {namespace.get('payload') or '?'})")

  build = report.get('toolchain') or {}
  if build.get('ok'):
    print(f"  toolchain  javac={build.get('javac')} d8={build.get('d8')} (ok)")
  else:
    print(f"  toolchain  {mark(False)}: {build.get('error')}")
  print(f"  plugin jar {'has AlbatrossPlugin' if build.get('support_class') else 'missing AlbatrossPlugin'}")
  provenance = report.get('provenance') or {}
  if provenance:
    print('  build      ' + format_build_info(provenance).replace('\n', '\n             '))
  lock = report.get('lock') or {}
  if lock.get('ok'):
    print(f"  lock       {lock.get('path')} (ok)")
  else:
    print(f"  lock       {mark(False)}: {lock.get('hint')}")

  if 'adb' in report:
    adb = report['adb']
    print(f"  adb        {adb.get('path') or mark(False) + ': not found'}")
    devices = report.get('devices')
    if devices is not None:
      if devices.get('ok'):
        print(f"  devices    {', '.join(devices['ids']) if devices['ids'] else '(none)'}")
        for item in devices.get('details') or []:
          print(f"             {item['id']}: sdk={item.get('sdk') or '?'} "
                f"abi={','.join(item.get('abi') or []) or '?'} "
                f"model={item.get('model') or '?'} root={'yes' if item.get('root') else 'no'}")
      else:
        print(f"  devices    {mark(False)}: {devices.get('error')}")

  print('doctor:', 'OK' if report['ok'] else 'FAILED')


def _cmd_doctor(args) -> int:
  report = _doctor_report(check_adb=not args.no_adb,
                          detailed=getattr(args, 'devices', False))
  if args.json:
    print(_json(report, indent=2, sort_keys=True))
  else:
    _print_doctor(report)
  return 0 if report['ok'] else 1


def _cmd_build_info(args) -> int:
  info = get_build_info()
  if args.json:
    report = dict(info)
    report['available'] = bool(info)
    if not info:
      report['reason'] = ('no albatross/_build_info.json in this install '
                          '(source checkout, or a wheel built without provenance)')
    print(_json(report, indent=2, sort_keys=True))
  else:
    print(format_build_info(info))
  return 0


def _cmd_resources(args) -> int:
  root = getattr(args, 'directory', None) or Configuration.resource_dir
  validation = resources.validate_resource_dir(root)
  if args.json:
    report = validation.to_dict()
    manifest = load_resource_build_info(root)
    if manifest:
      report['provenance'] = manifest
    print(_json(report, indent=2, sort_keys=True))
  else:
    print(validation.summary())
    print(f'root: {root}')
    manifest = load_resource_build_info(root)
    if manifest:
      print(f"build: albatross={manifest.get('framework', {}).get('commit')} "
            f"android={manifest.get('android', {}).get('commit')}")
  return 0 if validation.ok else 1


def _cmd_unpack(args) -> int:
  source = Path(Configuration.resource_dir)
  destination = Path(args.destination).expanduser()
  if destination.exists():
    if not destination.is_dir():
      print(f'albatross: error: {destination} exists and is not a directory', file=sys.stderr)
      return 1
    if any(destination.iterdir()) and not args.force:
      print(f'albatross: error: {destination} is not empty (use --force to overwrite)', file=sys.stderr)
      return 1

  copied = 0
  for relative in resources.iter_payload_files(source):
    target = destination / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source / relative, target)
    copied += 1
  print(f'unpacked {copied} file(s) from {source} to {destination}')
  validation = resources.validate_resource_dir(destination, require_all_abis=False)
  if not validation.ok:
    print(f'warning: {validation.summary()}', file=sys.stderr)
    return 1
  return 0


def _print_gradle_deps(payload) -> None:
  """Report project(...) dependencies resolved from build.gradle(.kts)."""
  if not isinstance(payload, dict) or not payload.get('enabled'):
    return
  bundled = payload.get('bundled') or []
  classpath = payload.get('classpath') or []
  compiled = set(payload.get('compiled') or ())
  if bundled:
    print('gradle deps (bundled): ' + ', '.join(item['project'] for item in bundled))
  if classpath:
    labels = [item['project'] + (' [compiled]' if item['project'] in compiled else '')
              for item in classpath]
    print('gradle deps (compileOnly): ' + ', '.join(labels))
  missing = payload.get('missing') or []
  if missing:
    print('gradle deps (not in settings): ' + ', '.join(missing))


def _cmd_build_plugin(args) -> int:
  from .plugin_builder import BuildOptions, build_plugin

  options = BuildOptions(
    source=args.source,
    output=args.output,
    classpath=tuple(args.classpath or ()),
    resource_dir=args.resource,
    use_resource_jars=not args.no_resource_jars,
    framework_sources=tuple(args.framework_source or ()),
    min_api=args.min_api,
    debug=args.debug,
    java_version=args.java_version,
    keep_intermediate=args.keep_intermediate,
    dry_run=args.dry_run,
    javac=args.javac,
    d8=args.d8,
    android_jar=args.android_jar,
    android_sdk=args.android_sdk,
    android_platform=args.android_platform,
    build_tools=args.build_tools,
    java_home=args.java_home,
    cwd=os.getcwd(),
    write_metadata=not args.no_metadata,
    require_plugin_class=args.require_plugin_class,
    plugin_class=args.plugin_class,
    use_gradle_deps=not args.no_gradle_deps,
    gradle_settings=args.gradle_settings,
    namespace=args.namespace,
  )
  # The content cache is on by default (like `inject --plugin <src>`); an
  # unchanged module is a ~0.1s cache hit instead of a full javac+d8 run.
  # `--no-cache` takes the same path (and still writes the cache) so the JSON
  # shape stays identical.
  from .plugin_builder import _resolve_output
  from .plugin_source import prepare_plugin
  plugin_source = _plugin_source_from_args(args, args.source)
  if plugin_source is not None:
    # Keep the historical artifact location when -o is omitted: the dex is
    # copied out of the cache instead of only living under ~/.cache.
    output = args.output
    if output is None:
      output = str(_resolve_output(Path(args.source).expanduser(), None))
    prepared = prepare_plugin(plugin_source, args.plugin_class, output=output,
                              dry_run=args.dry_run, rebuild=args.rebuild,
                              use_cache=not args.no_cache)
    build = prepared.build
    if args.json:
      print(_json(prepared.to_dict(), indent=2, sort_keys=True, ensure_ascii=False))
    elif args.dry_run:
      print('plugin build plan:')
      for command in (build.commands if build else ()):
        print('  ' + shlex.join(command))
      _print_gradle_deps(build.gradle_deps if build else {})
    else:
      size = build.size if build else 0
      classes = build.classes if build else 0
      print(f'plugin dex: {prepared.dex} ({size} bytes, {classes} classes)')
      if prepared.plugin_class:
        src = f' ({prepared.plugin_class_source})' if prepared.plugin_class_source else ''
        print(f'plugin class: {prepared.plugin_class}{src}')
      else:
        candidates = prepared.to_dict().get('plugin_classes') or []
        if candidates:
          print(f'plugin classes: {", ".join(candidates)} (pass --plugin-class explicitly)')
        else:
          print('plugin class: not detected (pass --plugin-class to inject)')
      tools = (build.tools if build else {}) or {}
      print(f'javac: {tools.get("javac")}')
      print(f'd8: {tools.get("d8")}')
      print(f'android.jar: {tools.get("android_jar")}')
      if build and build.support_sources:
        print(f'support sources: {", ".join(build.support_sources)}')
      print(f'cached: {"yes" if prepared.cached else "no"}')
      if prepared.fingerprint:
        print(f'fingerprint: {prepared.fingerprint}')
      sidecar = prepared.to_dict().get('sidecar')
      if sidecar:
        print(f'metadata: {sidecar}')
      _print_gradle_deps(prepared.to_dict().get('gradle'))
    return 0
  result = build_plugin(options)
  if args.json:
    print(_json(result.to_dict(), indent=2, sort_keys=True, ensure_ascii=False))
  elif args.dry_run:
    print('plugin build plan:')
    for command in result.commands:
      print('  ' + shlex.join(command))
    _print_gradle_deps(result.gradle_deps)
  else:
    print(f'plugin dex: {result.output} ({result.size} bytes, {result.classes} classes)')
    if result.plugin_class:
      source = f' ({result.plugin_class_source})' if result.plugin_class_source else ''
      print(f'plugin class: {result.plugin_class}{source}')
    elif result.plugin_classes:
      print(f'plugin classes: {", ".join(result.plugin_classes)} (pass --plugin-class explicitly)')
    else:
      print('plugin class: not detected (pass --plugin-class to inject)')
    tools = result.tools
    print(f'javac: {tools.get("javac")}')
    print(f'd8: {tools.get("d8")}')
    print(f'android.jar: {tools.get("android_jar")}')
    if result.support_sources:
      print(f'support sources: {", ".join(result.support_sources)}')
    _print_gradle_deps(result.gradle_deps)
    if result.sidecar:
      print(f'metadata: {result.sidecar}')
  return 0


def _cmd_plugin_list(args) -> int:
  from . import plugin_repo
  from .plugin_bundle import version_key
  from .plugin_store import default_version, list_installed, store_root

  if args.repo and not args.available:
    print('albatross: error: --repo requires --available', file=sys.stderr)
    return 2
  root = store_root()
  installed_by_name = {}
  for item in list_installed(root):
    installed_by_name.setdefault(item.name, []).append(item)
  available_by_name = {}
  if args.available:
    for entry in plugin_repo.catalog(offline=args.offline, refresh=args.refresh):
      if args.repo and entry.repo != args.repo:
        continue
      available_by_name.setdefault(entry.name, []).append(entry)
  rows = []
  for name in sorted(set(installed_by_name) | set(available_by_name)):
    default = default_version(root, name)
    installed_rows = [dict(item.to_dict(), default=(item.version == default))
                      for item in installed_by_name.get(name, [])]
    installed_versions = {item.version for item in installed_by_name.get(name, [])}
    available_rows = []
    for entry in sorted(available_by_name.get(name, []),
                        key=lambda item: version_key(item.version), reverse=True):
      available_rows.append(dict(entry.to_dict(),
                                 installed=entry.version in installed_versions))
    rows.append({'name': name, 'installed': installed_rows, 'available': available_rows})
  if args.json:
    print(_json({
      'command': 'plugin list',
      'plugins': rows,
      'repositories': [repo.to_dict() for repo in plugin_repo.list_repositories()],
    }, indent=2, sort_keys=True))
    return 0
  if not rows:
    print('no plugins installed' +
          ('' if args.available else ' (use --available to query repositories)'))
    return 0
  print(f'{"NAME":24} {"INSTALLED":18} {"AVAILABLE (repo)":28} CLASS')
  for row in rows:
    installed_text = ', '.join(item['version'] for item in row['installed']) or '-'
    if row['available']:
      latest = row['available'][0]
      available_text = f"{latest['version']} ({latest['repo']})"
      plugin_class = latest['plugin_class']
    else:
      available_text = '-'
      plugin_class = row['installed'][0]['plugin_class'] if row['installed'] else None
    print(f"{row['name']:24} {installed_text:18} {available_text:28} {plugin_class or '-'}")
  return 0


def _cmd_plugin_info(args) -> int:
  from . import plugin_repo
  from .plugin_bundle import version_key
  from .plugin_store import parse_spec, resolve

  name, version = parse_spec(args.spec)
  installed = None
  installed_error = None
  try:
    installed = resolve(args.spec)
  except PluginStoreError as exc:
    installed_error = exc
  entries = []
  repo_error = None
  try:
    entries = [entry for entry in plugin_repo.catalog(offline=args.offline, refresh=args.refresh)
               if entry.name == name
               and (version is None or entry.version == version)
               and (not args.repo or entry.repo == args.repo)]
    entries.sort(key=lambda item: version_key(item.version), reverse=True)
  except PluginRepoError as exc:
    repo_error = exc
  if installed is None and not entries:
    raise installed_error or repo_error or PluginStoreError(
      f'plugin {name!r} was not found', code='plugin_not_found')
  if args.json:
    print(_json({
      'command': 'plugin info',
      'name': name,
      'installed': installed.to_dict() if installed else None,
      'available': [entry.to_dict() for entry in entries],
    }, indent=2, sort_keys=True))
    return 0
  if installed is not None:
    print(f'{installed.name}@{installed.version} (installed)')
    print(f'  class: {installed.plugin_class or "-"}')
    for label, value in (('description', installed.description), ('author', installed.author),
                         ('support', installed.support)):
      if value:
        print(f'  {label}: {value}')
    print(f'  root: {installed.root}')
    print(f'  dex: {installed.dex or "-"}')
    print(f'  apk: {installed.apk or "-"}')
    print(f'  repo: {installed.repo or "-"}')
    print(f'  sha256: {installed.sha256 or "-"}')
    if installed.libs:
      print(f'  libs: {", ".join(item["abi"] for item in installed.libs)}')
  if entries:
    print('available:')
    for entry in entries:
      print(f'  {entry.version} ({entry.repo}) {entry.bundle_sha256[:12]} '
            f'{entry.bundle_size} bytes')
  return 0


def _cmd_plugin_install(args) -> int:
  from . import plugin_repo
  from .plugin_bundle import is_bundle_zip
  from .plugin_store import install_bundle, parse_spec

  target = args.target
  entry = None
  temporary = None
  is_git = plugin_repo.looks_like_git_url(target)
  is_url = plugin_repo.looks_like_url(target)
  if (is_git or is_url) and args.repo:
    raise PluginStoreError('--repo only applies to a repository plugin name', code='usage')
  if (is_git or is_url) and (args.offline or args.refresh):
    raise PluginStoreError('--offline/--refresh only apply to repository plugin names',
                           code='usage')
  if is_url and not is_git and args.ref:
    raise PluginStoreError('--ref only applies to git repository URLs', code='usage')
  try:
    if is_git:
      installed = plugin_repo.install_from_git(
        target, ref=args.ref, subpath=args.path, force=args.force, timeout=args.timeout)
    elif is_url:
      installed = plugin_repo.install_from_url(
        target, subpath=args.path, force=args.force, timeout=args.timeout)
    else:
      path = Path(target).expanduser()
      if path.is_dir() or path.is_file():
        if args.repo or args.offline or args.refresh:
          raise PluginStoreError(
            '--repo/--offline/--refresh only apply to a repository plugin name',
            code='usage')
      if path.is_dir():
        if args.ref:
          raise PluginStoreError('--ref only applies to git or archive sources', code='usage')
        selected = path
        if args.path:
          selected = (path / args.path).resolve()
          if not selected.is_dir():
            raise PluginStoreError(f'plugin directory not found: {selected}',
                                   code='plugin_not_found')
        installed = plugin_repo.install_from_local(
          selected, name=args.name, version=args.version,
          plugin_class=args.plugin_class, min_api=args.min_api,
          description=args.description or '', author=args.author or '',
          support=args.support or '',
          build_options=_plugin_source_from_args(
            args, selected, use_cache=not getattr(args, 'no_cache', False)),
          rebuild=getattr(args, 'rebuild', False),
          force=args.force, repo='dir')
      elif path.is_file():
        if args.ref:
          raise PluginStoreError('--ref only applies to git or archive sources', code='usage')
        suffix = path.suffix.lower()
        if suffix in ('.dex', '.apk'):
          installed = plugin_repo.install_from_local(
            path, name=args.name, version=args.version,
            plugin_class=args.plugin_class, min_api=args.min_api,
            description=args.description or '', author=args.author or '',
            support=args.support or '',
            force=args.force, repo='artifact')
        else:
          if args.name or args.version or args.plugin_class:
            raise PluginStoreError(
              '--name/--version/--plugin-class only apply to a source directory or a '
              '.dex/.apk', code='usage')
          if is_bundle_zip(path):
            if args.path:
              raise PluginStoreError('--path only applies to archives or directories',
                                     code='usage')
            installed = install_bundle(path, origin=str(path.resolve()), force=args.force)
          elif suffix != '.zip':
            raise PluginStoreError(
              f'unsupported plugin file {path}; expected a bundle .zip, .dex, .apk, '
              'or a plugin/source directory', code='usage')
          else:
            installed = plugin_repo.install_from_archive(
              path, origin=str(path.resolve()), subpath=args.path,
              repo='archive', force=args.force)
      else:
        raw = str(target)
        lowered = raw.lower()
        if (os.sep in raw or (os.altsep and os.altsep in raw)
            or raw.startswith(('.', '~'))
            or lowered.endswith(('.zip', '.dex', '.apk', '.jar', '.aar'))):
          raise PluginStoreError(f'plugin path not found: {raw}', code='plugin_not_found')
        if args.ref or args.path:
          raise PluginStoreError('--ref/--path only apply to git, archive or directory sources',
                                 code='usage')
        name, version = parse_spec(target)
        entries = plugin_repo.catalog(offline=args.offline, refresh=args.refresh,
                                      strict=bool(args.repo) or
                                      len(plugin_repo.list_repositories()) == 1)
        entry = plugin_repo.find_entry(name, version, repo=args.repo, entries=entries)
        temporary = tempfile.mkdtemp(prefix='albatross-plugin-')
        bundle = plugin_repo.download_bundle(entry, temporary, timeout=args.timeout)
        installed = install_bundle(
          bundle, repo=entry.repo, origin=entry.bundle_location(), force=args.force)
  finally:
    if temporary:
      shutil.rmtree(temporary, ignore_errors=True)
  if args.json:
    print(_json({'command': 'plugin install', 'plugin': installed.to_dict()},
                     indent=2, sort_keys=True))
  else:
    print(f'installed {installed.name}@{installed.version} -> {installed.root}')
    print(f'  class: {installed.plugin_class or "-"}')
    if installed.repo:
      print(f'  repo: {installed.repo}')
    artifact = installed.dex or installed.apk
    if artifact:
      print(f'  {"dex" if installed.dex else "apk"}: {artifact}')
    print(f'  use: albatross inject <package> --plugin {installed.name}')
  return 0


def _cmd_plugin_uninstall(args) -> int:
  from .plugin_store import uninstall

  removed = uninstall(args.spec, all_versions=args.all)
  if args.json:
    print(_json({'command': 'plugin uninstall', 'removed': removed}, indent=2))
  else:
    print('uninstalled ' + ', '.join(removed))
  return 0


def _cmd_plugin_publish(args) -> int:
  from . import plugin_repo
  from .plugin_bundle import ABIS, normalize_targets
  from .plugin_source import is_plugin_source

  if args.source and (args.dex or args.apk):
    print('albatross: error: pass either a source path or --dex/--apk, not both',
          file=sys.stderr)
    return 2
  build_options = None
  if args.source and is_plugin_source(args.source):
    build_options = _plugin_source_from_args(args, args.source, use_cache=True)
  libs = []
  for item in args.lib or []:
    abi, separator, path = item.partition(':')
    if separator and abi in ABIS and path:
      libs.append((abi, path))
    else:
      libs.append(item)
  result = plugin_repo.publish(
    args.source, name=args.name, version=args.version, repo_dir=args.repo,
    plugin_class=args.plugin_class, description=args.description or '',
    author=args.author or '', targets=normalize_targets(args.targets),
    support=args.support or '', min_api=args.min_api, dex=args.dex, apk=args.apk,
    libs=libs, build_options=build_options, rebuild=args.rebuild,
    bundle_url=args.bundle_url, bundle_out=args.bundle_out,
    dry_run=args.dry_run)
  if args.json:
    print(_json(result, indent=2, sort_keys=True))
    return 0
  prefix = 'planned' if result.get('dry_run') else 'published'
  print(f"{prefix} {result['name']}@{result['version']} -> {result['bundle']} "
        f"({result['size']} bytes, sha256 {result['sha256']})")
  print(f"plugin class: {result['plugin_class']}")
  from .plugin_repo import is_absolute_bundle_url
  if is_absolute_bundle_url(result.get('bundle_url') or ''):
    print(f"bundle url: {result['bundle_url']} "
          f"(upload {result['bundle']}, sha256 {result['sha256']})")
  if result.get('index'):
    print(f"index: {result['index']} (latest {result['latest']})")
  return 0


def _repo_by_name(name):
  from . import plugin_repo

  match = next((repo for repo in plugin_repo.list_repositories() if repo.name == name), None)
  if match is None:
    raise PluginRepoError(f'repository {name!r} is not configured', code='plugin_not_found')
  return match


def _cmd_repo_list(args) -> int:
  from . import plugin_repo

  rows = []
  for repo in plugin_repo.list_repositories():
    row = repo.to_dict()
    try:
      result = plugin_repo.fetch_index(repo, offline=args.offline)
      row.update({
        'index': result.location,
        'plugins': len(result.data['plugins']),
        'versions': sum(len(plugin['versions']) for plugin in result.data['plugins']),
        'cached': result.from_cache,
        'fetched_at': result.fetched_at,
      })
    except PluginRepoError as exc:
      row['error'] = str(exc)
    rows.append(row)
  if args.json:
    print(_json({'command': 'repo list', 'repositories': rows}, indent=2, sort_keys=True))
    return 0
  if not rows:
    print('no repositories configured; use `albatross repo add NAME URL`')
    return 0
  for row in rows:
    status = (f"{row['plugins']} plugins, {row['versions']} versions"
              if 'error' not in row else f"error: {row['error']}")
    print(f"{row['name']:16} {row['url']} (priority {row['priority']}) {status}")
  return 0


def _cmd_repo_add(args) -> int:
  from . import plugin_repo

  repo = plugin_repo.add_repository(args.name, args.url, priority=args.priority)
  if args.json:
    print(_json({'command': 'repo add', 'repository': repo.to_dict()},
                     indent=2, sort_keys=True))
  else:
    print(f"added repository {repo.name} -> {repo.url}")
  return 0


def _cmd_repo_remove(args) -> int:
  from . import plugin_repo

  if not plugin_repo.remove_repository(args.name):
    print(f'albatross: error: repository {args.name!r} is not configured', file=sys.stderr)
    return 1
  if args.json:
    print(_json({'command': 'repo remove', 'name': args.name}, indent=2))
  else:
    print(f'removed repository {args.name}')
  return 0


def _cmd_repo_refresh(args) -> int:
  from . import plugin_repo

  repositories = ([_repo_by_name(args.name)] if args.name
                  else plugin_repo.list_repositories())
  if not repositories:
    print('no repositories configured; use `albatross repo add NAME URL`')
    return 1
  rows = []
  failed = False
  for repo in repositories:
    try:
      result = plugin_repo.fetch_index(repo, refresh=True)
      rows.append({
        'name': repo.name,
        'url': repo.url,
        'index': result.location,
        'plugins': len(result.data['plugins']),
        'versions': sum(len(plugin['versions']) for plugin in result.data['plugins']),
        'cached': result.from_cache,
      })
      if not args.json:
        print(f"{repo.name}: {len(result.data['plugins'])} plugins")
    except PluginRepoError as exc:
      failed = True
      rows.append({'name': repo.name, 'url': repo.url, 'error': str(exc)})
      if not args.json:
        print(f'albatross: error: {repo.name}: {exc}', file=sys.stderr)
  if args.json:
    print(_json({'command': 'repo refresh', 'repositories': rows},
                     indent=2, sort_keys=True))
  return 1 if failed else 0


def _resolve_plugin_reference(args):
  """Resolve ``--plugin NAME[@VER]`` through the local store before planning."""
  from .plugin_store import looks_like_plugin_ref, resolve

  value = getattr(args, 'plugin', None)
  if not value or not looks_like_plugin_ref(value):
    return None
  entry = resolve(value)
  if not args.plugin_class:
    if not entry.plugin_class:
      raise PluginInjectionError(
        f'{entry.name}@{entry.version} has no plugin_class; pass --plugin-class')
    args.plugin_class = entry.plugin_class
    args._plugin_class_source = 'store'
  artifact = entry.artifact()
  if not artifact:
    raise PluginInjectionError(
      f'{entry.name}@{entry.version} has no dex/apk artifact')
  args.plugin = artifact
  return entry


class _Tee:
  """Write console output to the terminal and a transcript file."""
  def __init__(self, *streams):
    self.streams = streams
    self._lock = threading.Lock()

  def write(self, data):
    with self._lock:
      for stream in self.streams:
        try:
          stream.write(data)
          stream.flush()
        except Exception:
          pass
    return len(data)

  def flush(self):
    with self._lock:
      for stream in self.streams:
        try:
          stream.flush()
        except Exception:
          pass

  def isatty(self):
    return False


def _maybe_lock(args):
  if not getattr(args, 'lock', False):
    return None
  from .devicelock import DeviceLock
  lock = DeviceLock(purpose=getattr(args, 'lock_purpose', 'albatross CLI'),
                    expect=getattr(args, 'lock_expect', '30m'),
                    owner=getattr(args, 'lock_owner', None))
  serial = lock.acquire(args.device)
  args.device = serial
  lock.start_heartbeat()
  return lock


def _open_device(args):
  import albatross

  def connect():
    device = albatross.get_device(args.device)
    if not args.verbose:
      # Force the root client connection here so its handshake logs are also
      # covered by the stdout redirection below.
      try:
        device.client.quiet = True
      except Exception:
        pass
    return device

  if args.json or not args.verbose:
    # Connection-time RPC logs go to stdout by default; keep them off the
    # console/JSON stdout stream (stderr keeps --verbose readable).
    import contextlib
    with contextlib.redirect_stdout(sys.stderr):
      return connect()
  return connect()


def _maybe_pick_process(args, device, target, interactive):
  """Prompt for a process only when the selection is genuinely ambiguous."""
  if not target or args.process or args.pid is not None or args.json:
    return
  if not interactive or getattr(args, 'no_interactive', False):
    return
  from .processes import AmbiguousProcessError, list_processes, select_process
  try:
    processes = list_processes(device, target, include_address=False)
    select_process(processes, None, target=target, first=getattr(args, 'first', False))
    return
  except AmbiguousProcessError as exc:
    print(exc, file=sys.stderr)
    try:
      answer = input(f'select process [1-{len(processes)}]: ').strip()
      index = int(answer)
      if not 1 <= index <= len(processes):
        raise ValueError
    except (EOFError, ValueError, KeyboardInterrupt):
      raise AlbatrossException('no process selected') from None
    # Select by pid: two processes can share the same full name, and a name
    # spec would then stay ambiguous after the user picked one of them.
    args.process = str(processes[index - 1].pid)
  except Exception:
    return


def _cmd_namespace_map(args) -> int:
  """打印/反查类的确定性映射（canonical FQCN <-> 目标命名空间 FQCN）。"""
  from . import class_map
  from .dex_namespace import DexNamespaceError, validate_namespace
  from .injection_namespace import payload_namespace
  raw = getattr(args, 'namespace', None) or payload_namespace()
  try:
    namespace = validate_namespace(raw)
  except DexNamespaceError as exc:
    print(f'albatross: error: {exc}', file=sys.stderr)
    return 2

  def _target(relative):
    if class_map.is_canonical(namespace):
      mapped = relative
    else:
      mapped = class_map.map_relative(namespace, relative)
    return namespace + '.' + mapped.replace('/', '.')

  def _normalize_class(value):
    text = str(value or '').strip()
    if text.startswith('L') and text.endswith(';'):
      text = text[1:-1]
    return text.replace('/', '.')

  forward = {class_map.canonical_fqcn(rel): _target(rel)
             for rel in class_map.framework_classes()}
  if getattr(args, 'encode', None):
    canonical = _normalize_class(args.encode)
    if '.' not in canonical:
      print(f'albatross: --encode needs a canonical FQCN, got {args.encode!r}',
            file=sys.stderr)
      return 1
    mapped = forward.get(canonical)
    if mapped is None:
      if canonical.startswith(class_map.DEFAULT_NAMESPACE + '.'):
        # 框架类清单是唯一权威；canonical 命名空间下的其它类（插件 own 类/目标
        # app 类）映射取决于构建上下文，不能用一个"包不变只换类名"猜。
        print(f'albatross: {args.encode!r} is not a framework class; plugin own '
              f'classes are mapped relative to the plugin source/entry package '
              f'(build-plugin --namespace), target app classes are not mapped',
              file=sys.stderr)
        return 1
      mapped = class_map.map_fqcn(namespace, canonical)
    if args.json:
      print(_json({'namespace': namespace, 'canonical': canonical, 'mapped': mapped}))
    else:
      print(f'{canonical} -> {mapped}')
    return 0
  if getattr(args, 'decode', None):
    needle = _normalize_class(args.decode)
    inverse = {mapped: canonical for canonical, mapped in forward.items()}
    canonical = inverse.get(needle)
    if canonical is None:
      # 只给简单名时才允许跨包候选；带包名的输入必须精确命中，否则一个错包/
      # 错命名空间的 FQCN 会被静默"解码"成某个同简单名的框架类。
      if '.' not in needle:
        hits = sorted(name for mapped, name in inverse.items()
                      if mapped.rpartition('.')[2] == needle)
        if len(hits) > 1:
          if args.json:
            print(_json({'namespace': namespace, 'mapped': args.decode,
                         'candidates': hits}))
          else:
            print(f'albatross: {args.decode!r} is ambiguous: {hits}', file=sys.stderr)
          return 1
        if hits:
          canonical = hits[0]
      if canonical is None:
        print(f'albatross: {args.decode!r} not found in namespace {namespace!r}'
              + ('' if '.' not in needle else
                 '; if it belongs to another namespace, pass --namespace <that>'),
              file=sys.stderr)
        return 1
    if args.json:
      print(_json({'namespace': namespace, 'mapped': args.decode, 'canonical': canonical}))
    else:
      print(f'{args.decode} -> {canonical}')
    return 0
  rows = [{'canonical': canonical, 'mapped': mapped}
          for canonical, mapped in sorted(forward.items())]
  if args.json:
    print(_json({'namespace': namespace, 'class_map_version': class_map.CLASS_MAP_VERSION,
                 'classes': rows}, indent=2, sort_keys=True))
  else:
    print(f'namespace {namespace} (class_map v{class_map.CLASS_MAP_VERSION}, '
          f'{len(rows)} classes)')
    for row in rows:
      print(f"  {row['canonical']} -> {row['mapped']}")
  return 0


def _cmd_namespace(args) -> int:
  """查看/切换"设备上那份 app agent dex 的命名空间"（= 下次注入的默认值）。

  设备端只有一份 agent dex，所以"默认命名空间"就是设备记录（namespace + resource
  sha）；本命令只改这份内容和记录，**不动运行中的进程**（它们要 --restart 才换）。
  """
  from .injection_namespace import (
    namespace_status as payload_namespace_status, payload_namespace, resolve_namespace)
  import albatross
  action = getattr(args, 'namespace_command', None) or 'show'
  # 参数校验放在开设备之前：非法命名空间不该触发部署/占用设备
  if action == 'set':
    from .dex_namespace import DexNamespaceError, validate_namespace
    try:
      args.namespace_value = validate_namespace(args.namespace_value)
    except DexNamespaceError as exc:
      print(f'albatross: error: {exc}', file=sys.stderr)
      return 2
  lock = None
  try:
    if action != 'show':
      lock = _maybe_lock(args)
    device = _open_device(args)
    serial = getattr(device, 'serial_no', None) or getattr(device, 'device_id', None)
    if action == 'show':
      status = device.agent_namespace_status(package=getattr(args, 'package', None))
      payload = payload_namespace_status()
      result = {'command': 'namespace', 'action': 'show', 'device': serial,
                'status': status, 'payload': payload}
      if args.json:
        print(_json(result, indent=2, sort_keys=True))
      else:
        print(f'  device: {serial}')
        print(f"  namespace      {status['namespace']} (recorded: {status['recorded']}; "
              f"resource: {status['resource_namespace']})")
        from .injection_namespace import mapped_class_name
        print(f"  core class     {mapped_class_name(status['namespace'], 'core/Albatross')} "
              '(canonical qing/albatross/core/Albatross)')
        print(f"  device dex     {status['device_path']}  md5={status['device_md5']}")
        print(f"  host rebuild   {status['host_dex']}  md5={status['host_md5']}  "
              f"({'match' if status['matches'] else 'MISMATCH'})")
        state = 'ok' if payload['ok'] else 'MISMATCH'
        print(f"  payload        configured={payload['configured']} "
              f"payload={payload['payload']} ({state})")
        if payload.get('mismatch'):
          print(f'  warning        {payload["mismatch"]}')
        live = status.get('live') or []
        if getattr(args, 'package', None):
          if live:
            for item in live:
              value = item.get('namespace') or '(not injected / unknown)'
              print(f"  live           pid {item['pid']} -> {value}")
          else:
            print(f"  live           no running java process for {args.package}")
      return 0 if status['matches'] and payload['ok'] else 1

    if action == 'set':
      target = args.namespace_value
    elif action == 'random':
      target = resolve_namespace(None, random=True, seed=getattr(args, 'seed', None))
    elif action == 'reset':
      # reset = 回到"载荷实际构建时"的前缀（不是配置值：配置可能被改成另一套）
      target = payload_namespace()
    else:
      print(f'albatross: error: unknown namespace action {action!r}', file=sys.stderr)
      return 2
    namespace = device.set_agent_namespace(target)
    status = device.agent_namespace_status()
    result = {'command': 'namespace', 'action': action, 'device': serial,
              'namespace': namespace, 'status': status}
    if args.json:
      print(_json(result, indent=2, sort_keys=True))
    else:
      print(f"namespace set to {namespace} on {serial}")
      print(f"  pushed {status['host_dex']} -> {status['device_path']}")
      print(f"  recorded namespace: {status['recorded']}")
      print('  note: running processes keep their own namespace; the next injection / cold '
            'start uses this one (switch a live process with --restart)')
    return 0
  finally:
    if lock is not None:
      lock.release()
    albatross.destroy()


def _warn_namespace_mismatch() -> str | None:
  """配置的 namespace 与 payload 实际命名空间不一致时告警（返回说明文本）。"""
  try:
    from .injection_namespace import namespace_mismatch
    mismatch = namespace_mismatch()
  except Exception:
    return None
  if mismatch:
    print(f'albatross: warning: {mismatch}', file=sys.stderr)
  return mismatch


def _human_size(size) -> str:
  try:
    value = float(size or 0)
  except (TypeError, ValueError):
    return '?'
  for unit in ('B', 'KB', 'MB', 'GB'):
    if value < 1024 or unit == 'GB':
      return f'{value:.1f}{unit}' if unit != 'B' else f'{int(value)}B'
    value /= 1024
  return f'{value:.1f}GB'


def _cmd_namespace_cache(args) -> int:
  """重建缓存自省/清理（纯主机侧，不需要设备）。"""
  from .dex_namespace import cache_dir, cache_entries, clear_cache
  from .injection_namespace import pinned_device_map, pinned_namespaces
  action = getattr(args, 'cache_command', None) or 'list'
  if action == 'list':
    entries = cache_entries()
    pins = pinned_namespaces()
    devices = pinned_device_map()
    for entry in entries:
      entry['pinned'] = (entry.get('target'), entry.get('input_sha256')) in pins
      entry['devices'] = devices.get(entry.get('target')) or []
    total = sum(entry.get('size') or 0 for entry in entries)
    root = cache_dir()
    result = {'command': 'namespace', 'action': 'cache-list', 'root': root,
              'total_size': total, 'entries': entries}
    if args.json:
      print(_json(result, indent=2, sort_keys=True))
    else:
      pinned_count = sum(1 for entry in entries if entry.get('pinned'))
      print(f'cache: {root} ({len(entries)} entries, {_human_size(total)}; '
            f'{pinned_count} pinned by device records)')
      for entry in entries:
        when = time.strftime('%m-%d %H:%M', time.localtime(entry.get('mtime') or 0))
        marks = []
        if entry.get('pinned'):
          marks.append('pinned')
        if entry.get('devices'):
          marks.append('devices=' + ','.join(entry['devices']))
        print(f"  {str(entry.get('target')):<22} {str(entry.get('kind')):<10} "
              f"{_human_size(entry.get('size')):<8} {when}  "
              f"{' '.join(marks):<28} {os.path.basename(str(entry.get('input') or ''))}")
      print('  note: entries pinned by a device namespace record are never pruned; '
            'clear them only if that device no longer needs the namespace')
    return 0

  if action == 'clear':
    target = None if getattr(args, 'all', False) else getattr(args, 'target', None)
    if target is None and not getattr(args, 'all', False):
      print('albatross: error: pass --target NS (only that namespace) or --all', file=sys.stderr)
      return 2
    pins = {pin[0] for pin in pinned_namespaces()}
    if target is not None and target in pins:
      print(f'albatross: warning: {target} is pinned by a device namespace record; '
            f'the next `namespace set` on that device will rebuild it (~1s)',
            file=sys.stderr)
    removed, freed = clear_cache(target)
    result = {'command': 'namespace', 'action': 'cache-clear', 'target': target,
              'removed': removed, 'freed': freed}
    if args.json:
      print(_json(result, indent=2, sort_keys=True))
    else:
      scope = 'all namespaces' if target is None else f'namespace {target}'
      print(f'cache cleared: {removed} entr{"y" if removed == 1 else "ies"} '
            f'({_human_size(freed)}) for {scope}')
    return 0

  print(f'albatross: error: unknown cache action {action!r}', file=sys.stderr)
  return 2


def _cmd_inject(args) -> int:
  from .plugin_inject import InjectOptions, inject_plugin, plan_injection, resolve_plugin

  # 早于插件编译：配置/载荷命名空间不一致会让 javac 走错 classpath，先在 stderr 说清楚
  namespace_mismatch = _warn_namespace_mismatch()

  if args.process and args.pid is not None:
    print('albatross: error: --process and --pid cannot be used together', file=sys.stderr)
    return 2
  if args.process and not args.target:
    print('albatross: error: --process requires a target package', file=sys.stderr)
    return 2
  store_entry = _resolve_plugin_reference(args)
  plugin_source = _plugin_source_from_args(args, include_namespace=False)
  options = InjectOptions(
    plugin_dex=None if plugin_source else args.plugin,
    plugin_class=args.plugin_class,
    plugin_class_source=getattr(args, '_plugin_class_source', None),
    target=args.target,
    pid=args.pid,
    mode=args.mode,
    plugin_lib=args.plugin_lib,
    plugin_params=args.plugin_params,
    plugin_flags=args.plugin_flags,
    restart=args.restart,
    reload=args.reload,
    start_wait=args.start_wait,
    activity=args.activity,
    processes=args.processes,
    component_types=args.component_types,
    raise_on_fail=not args.allow_failures,
    check_class=not args.skip_class_check,
    plugin_source=plugin_source,
    rebuild=args.rebuild,
    use_cache=not args.no_cache,
    namespace=args.namespace,
    random_namespace=args.random_namespace,
    namespace_seed=args.namespace_seed,
  )

  if args.dry_run:
    resolved, prepared = resolve_plugin(options, dry_run=True)
    plan = plan_injection(
      resolved,
      allow_missing_dex=prepared is not None,
      allow_missing_class=prepared is not None and not prepared.plugin_class,
    )
    # Same envelope as the real run so `--json` consumers can branch on command.
    from .injection_namespace import describe as describe_namespace, resolve_namespace
    plan['namespace'] = resolve_namespace(plan.get('namespace'),
      random=plan.get('random_namespace'), seed=plan.get('namespace_seed'))
    try:
      plan['namespace_note'] = describe_namespace(plan['namespace'])
    except Exception as exc:  # resource 缺失时 dry-run 仍要能跑（只看计划）
      plan['namespace_note'] = f'{plan["namespace"]} (resource unavailable: {exc})'
    plan['namespace_mismatch'] = namespace_mismatch
    plan['command'] = 'inject'
    plan['dry_run'] = True
    if prepared is not None:
      plan['plugin_source'] = prepared.source
      plan['plugin_build'] = prepared.to_dict()
    if store_entry is not None and not args.plugin_lib and store_entry.libs:
      plan['plugin_lib'] = 'auto'
      plan['plugin_libs'] = {'abis': store_entry.lib_abis(), 'root': store_entry.root}
    from .plugin_inject import payload_capabilities
    plan['agent_only_supported'], plan['system_server_raw'] = payload_capabilities()
    if args.json:
      print(_json(plan, indent=2, sort_keys=True))
    else:
      print('inject plan:')
      for key in ('mode', 'target', 'pid', 'agent_only', 'plugin', 'plugin_class',
                  'plugin_class_source', 'plugin_source', 'plugin_lib', 'plugin_libs',
                  'plugin_params', 'plugin_flags', 'restart', 'reload', 'activity',
                  'launch_processes', 'launch_component_types'):
        print(f'  {key}: {plan.get(key)}')
      print(f'  class: {plan["class_check"]}')
      print(f'  namespace: {plan.get("namespace_note")}')
      if plan.get('namespace_mismatch'):
        print(f"  warning: {plan['namespace_mismatch']}")
      build = plan.get('plugin_build') or {}
      if build.get('commands'):
        print('  build:')
        for command in build['commands']:
          print('    ' + shlex.join(command))
      print(f"  agent_only_supported: {plan.get('agent_only_supported')}")
      print(f"  system_server_raw: {plan.get('system_server_raw')}")
    return 0

  # Compile before touching a device/lock: source/toolchain errors fail fast.
  options, prepared = resolve_plugin(options)
  # Fail on bad plugin/class arguments before acquiring a device lock or device.
  plan_injection(options)

  # Read piped commands before touching the device: adb child processes can
  # inherit (and consume) stdin during the connection handshake.
  lines, interactive = _console_plan(args)
  run_console = bool(lines) or interactive
  import albatross
  device = None
  lock = None
  try:
    lock = _maybe_lock(args)
    device = _open_device(args)
    if store_entry is not None and not options.plugin_lib and store_entry.libs:
      try:
        abi = device.cpu_abi
      except Exception:
        abi = None
      lib = store_entry.pick_lib(abi) if abi else None
      if lib:
        options.plugin_lib = lib
      else:
        print(f"albatross: warning: {store_entry.name}@{store_entry.version} has no "
              f"library for ABI {abi or 'unknown'} "
              f"(ships {', '.join(store_entry.lib_abis())})", file=sys.stderr)
    if args.process and args.mode == 'attach':
      from .processes import list_processes, select_process
      processes = list_processes(device, args.target, include_address=False)
      selected = select_process(processes, args.process, target=args.target,
                                first=args.first)
      options.pid = selected.pid
    result = inject_plugin(device, options, prepared=prepared)
    # Machine consumers get the same `command` envelope as every other event;
    # the console path prints this as the first JSONL line before rpc events.
    result['command'] = 'inject'
    if args.mode == 'attach' and args.target:
      try:
        from .processes import list_processes, select_process
        processes = list_processes(device, args.target, include_address=True)
        result['processes'] = [item.to_dict() for item in processes]
        try:
          selected = select_process(processes, args.process, target=args.target,
                                    first=args.first)
          result['pid'] = selected.pid
          result['process'] = selected.name
        except Exception:
          pass
      except Exception:
        pass
    if run_console and args.mode == 'attach':
      _maybe_pick_process(args, device, args.target, interactive)
    if args.json:
      # Keep stdout parseable: one compact line for the injection result when
      # console events follow, pretty JSON otherwise.
      print(_json(result, sort_keys=True) if run_console
            else _json(result, indent=2, sort_keys=True))
    else:
      serial = result.get('device') or args.device or '?'
      plugin = result.get('plugin_class') or 'app_agent'
      if result.get('mode') == 'launch':
        print(f"launch queued on {serial}: {result.get('target')} <- {plugin}")
      else:
        pids = result.get('pids') or []
        print(f"attached on {serial}: {result.get('target')} <- {plugin} "
              f"(pids: {pids if pids else 'none'})")
      if not result.get('ok'):
        print('injection did not report a successful load', file=sys.stderr)
      namespace = result.get('namespace')
      if namespace and namespace != result.get('resource_namespace'):
        print(f"framework namespace: {namespace} "
              f"(resource: {result.get('resource_namespace')})")
      if result.get('reloaded'):
        pids = ', '.join(str(pid) for pid in result['reloaded'])
        print(f'reloaded plugin in-process on pid(s) {pids} '
              '(agent dex/lib changes still need --restart)')
      already = result.get('already_loaded')
      if already:
        # 静默失败的老坑：上一次注入的插件实例还在进程里，load_plugin 命中 pluginCache
        # 只回 DEX_ALREADY_LOAD——设备上的 dex 文件更新了，跑的还是旧类。
        pids = ', '.join(str(pid) for pid in already)
        print(f'albatross: warning: the plugin is already loaded in pid(s) {pids}; this run '
              'only updated the dex on the device, the process keeps running the old classes. '
              'Use --reload (in-process reload) or --restart (restart the app).',
              file=sys.stderr)
      if result.get('agent_stale'):
        pids = ', '.join(str(pid) for pid in result['agent_stale'])
        print(f'albatross: warning: the albatross lib/agent mapped in pid(s) {pids} was '
              'replaced on disk; --reload cannot swap the agent, use --restart.',
              file=sys.stderr)

    if run_console:
      return _run_inject_console(args, device, result, lines, interactive)
    return 0 if result.get('ok') or args.allow_failures else 1
  finally:
    if lock is not None:
      lock.release()
    albatross.destroy()


def _read_command_file(path: str) -> list[str]:
  try:
    if path == '-':
      text = sys.stdin.read()
    else:
      with open(path, encoding='utf-8') as fp:
        text = fp.read()
  except OSError as exc:
    raise AlbatrossException(f'cannot read command file {path}: {exc}') from None
  return [line for line in text.splitlines() if line.strip()]


def _piped_lines() -> list[str]:
  """Commands piped on stdin (non-tty); an empty/closed stdin yields []."""
  if sys.stdin is None:
    return []
  try:
    if sys.stdin.isatty():
      return []
  except Exception:
    return []
  # Don't block if stdin is an open pipe with no data yet (some CI runners
  # keep it open); give immediate producers a short grace period.
  try:
    import select
    if not select.select([sys.stdin], [], [], 0.1)[0]:
      return []
  except (ImportError, OSError, ValueError):
    pass
  try:
    text = sys.stdin.read()
  except Exception:
    return []
  return [line for line in text.splitlines() if line.strip()]


def _console_plan(args, *, allow_connect_only: bool = False):
  """Decide what to do after connecting: (lines, interactive).

  ``(None, True)`` starts the prompt, a list runs a batch, and
  ``(None, False)`` only reports the connection (``rpc`` without commands).
  """
  lines = list(getattr(args, 'console_command', None) or ())
  for path in getattr(args, 'command_file', None) or ():
    lines.extend(_read_command_file(path))
  if lines:
    return lines, False
  if getattr(args, 'no_interactive', False):
    return (None, False) if allow_connect_only else ([], False)
  try:
    stdin_tty = sys.stdin is not None and sys.stdin.isatty()
  except Exception:
    stdin_tty = False
  if getattr(args, 'interactive', False) or (stdin_tty and not args.json):
    return None, True
  piped = _piped_lines()
  if piped:
    return piped, False
  if allow_connect_only:
    return None, False
  return [], False


def _run_inject_console(args, device, result, lines, interactive) -> int:
  pid = None
  target = args.target
  wait_for_process = False
  require_injected = True
  if args.mode == 'attach':
    if args.pid is not None:
      pid = args.pid
    elif not target:
      print('albatross: error: no injected process to connect to', file=sys.stderr)
      return 1
  else:
    wait_for_process = True
    require_injected = False
    target = args.target
  return _run_console(args, device, target=target, pid=pid,
                      process=getattr(args, 'process', None),
                      first=getattr(args, 'first', False),
                      wait_for_process=wait_for_process,
                      require_injected=require_injected,
                      lines=lines, interactive=interactive)


def _run_console(args, device, *, target=None, pid=None, lines=None, interactive=True,
                 process=None, first=False, wait_for_process=False,
                 require_injected=True, inject_info=None) -> int:
  from .rpc_console import connect_and_run_device, connect_app_client

  transcript = None
  output_stream = None
  error_stream = None
  path = getattr(args, 'transcript', None)
  if path:
    try:
      mode = 'a' if getattr(args, 'transcript_append', False) else 'w'
      transcript = open(path, mode, encoding='utf-8')
      try:
        os.chmod(path, 0o600)
      except OSError:
        pass
    except OSError as exc:
      message = f'cannot open transcript {path}: {exc}'
      if args.json:
        print(_json({'ok': False, 'command': 'transcript', 'error': message},
                         ensure_ascii=False))
      else:
        print(f'albatross: error: {message}', file=sys.stderr)
      return 1
    output_stream = _Tee(sys.stdout, transcript)
    error_stream = _Tee(sys.stderr, transcript)
  out = output_stream or sys.stdout
  err = error_stream or sys.stderr
  if inject_info:
    if args.json:
      event = {'command': 'inject', 'ok': True}
      for key in ('target', 'pids', 'device', 'mode', 'processes', 'process'):
        if inject_info.get(key) is not None:
          event[key] = inject_info[key]
      print(_json(event, ensure_ascii=False), file=out)
    else:
      print(f"injected app_agent (pids: {inject_info.get('pids') or 'none'})", file=err)
  if not args.json and (lines or interactive):
    where = f'{target} (pid {pid})' if target and pid else (target or f'pid {pid}')
    print(f'waiting for the app_agent RPC endpoint of {where} (up to {args.connect_timeout:.0f}s)',
          file=err)

  def reconnect():
    # A restarted app process has no agent unless a launch rule is armed, so
    # reconnect doubles as "inject the app_agent if it is missing".
    _ensure_injected(device, target, None if target else pid,
                     process=process, first=first)
    return connect_app_client(
      device, target=target if target else None,
      pid=None if target else pid, timeout=args.connect_timeout,
      process=process, first=first, wait_for_process=True,
      require_injected=False)

  try:
    return connect_and_run_device(
      device, target=target, pid=pid, timeout=args.connect_timeout,
      commands=lines if lines else None, interactive=interactive,
      verbose=args.verbose, json_output=args.json,
      fail_fast=getattr(args, 'fail_fast', False),
      timing=getattr(args, 'timing', False),
      output_stream=output_stream, error_stream=error_stream,
      reconnect=reconnect, auto_reconnect=getattr(args, 'auto_reconnect', True),
      subscribe=getattr(args, 'subscribe', False),
      process=process, first=first, wait_for_process=wait_for_process,
      require_injected=require_injected,
      retry_unsafe=getattr(args, 'retry_unsafe', False),
      no_history=getattr(args, 'no_history', False),
      keep_forward=getattr(args, 'keep_forward', False),
      events_file=getattr(args, 'events', None),
    )
  except Exception as exc:
    if args.json:
      print(_json(_error_event('connect', exc), ensure_ascii=False), file=out)
    else:
      print(f'albatross: error: {exc}', file=err)
    return _exit_code(exc)
  finally:
    if transcript is not None:
      transcript.close()


def _ensure_injected(device, target, pid, *, process=None, first=False):
  """Inject the app_agent into the selected process when it has no RPC yet."""
  from .processes import describe_process, list_processes, select_process

  if pid is not None:
    selected = describe_process(device, pid, target)
  else:
    processes = list_processes(device, target, include_address=True)
    selected = select_process(processes, process, target=target, first=first)
  if selected.injected:
    return None
  from .plugin_inject import InjectOptions, inject_plugin
  result = inject_plugin(device, InjectOptions(
    plugin_dex=None, plugin_class=None, target=target, pid=selected.pid,
    mode='attach', raise_on_fail=True,
  ))
  if not result.get('ok'):
    raise AlbatrossException(f'agent-only injection failed: {result}')
  return result


def _cmd_list_processes(args, device) -> int:
  from .processes import describe_process, list_processes
  serial = getattr(device, 'serial_no', None) or getattr(device, 'device_id', None)
  if args.pid is not None:
    processes = [describe_process(device, args.pid, args.target)]
  else:
    processes = list_processes(device, args.target, include_address=True)
  payload = {
    'command': 'processes',
    'ok': True,
    'target': args.target,
    'serial': serial,
    'count': len(processes),
    'processes': [item.to_dict() for item in processes],
  }
  if args.json:
    print(_json(payload, ensure_ascii=False))
    return 0
  where = args.target or f'pid {args.pid}'
  if not processes:
    print(f'no Java processes for {where} on {serial}')
    return 0
  print(f'Java processes for {where} on {serial}:')
  for index, item in enumerate(processes, 1):
    print(f'  [#{index}] {item.label()}')
  return 0


def _cmd_rpc(args) -> int:
  if not args.target and args.pid is None:
    print('albatross: error: a target package or --pid is required', file=sys.stderr)
    return 2
  if args.process and args.pid is not None:
    print('albatross: error: --process and --pid cannot be used together', file=sys.stderr)
    return 2
  if args.process and not args.target:
    print('albatross: error: --process requires a target package', file=sys.stderr)
    return 2
  import albatross
  if getattr(args, 'list_processes', False):
    lock = None
    try:
      lock = _maybe_lock(args)
      device = _open_device(args)
      return _cmd_list_processes(args, device)
    finally:
      if lock is not None:
        lock.release()
      albatross.destroy()
  # Read piped commands before adb/lock children can inherit stdin.
  lines, interactive = _console_plan(args, allow_connect_only=True)
  device = None
  lock = None
  try:
    lock = _maybe_lock(args)
    device = _open_device(args)
    inject_info = None
    if getattr(args, 'inject_if_needed', False):
      try:
        inject_info = _ensure_injected(device, args.target, args.pid,
                                       process=args.process, first=args.first)
      except Exception as exc:
        if args.json:
          print(_json(_error_event('inject', exc), ensure_ascii=False))
        else:
          print(f'albatross: error: {exc}', file=sys.stderr)
        return _exit_code(exc)
    if interactive:
      _maybe_pick_process(args, device, args.target, interactive)
    return _run_console(args, device, target=args.target, pid=args.pid,
                        process=args.process, first=args.first,
                        wait_for_process=False,
                        require_injected=not getattr(args, 'inject_if_needed', False),
                        lines=lines, interactive=interactive,
                        inject_info=inject_info)
  finally:
    if lock is not None:
      lock.release()
    albatross.destroy()


def _add_console_options(parser, *, list_processes=False):
  """Options shared by ``inject`` (post-injection console) and ``rpc``."""
  parser.add_argument('-i', '--interactive', action='store_true',
                      help='open the interactive prompt (default: when stdin is a tty)')
  parser.add_argument('--no-interactive', action='store_true',
                      help='do not open the console prompt')
  parser.add_argument('-c', '--command', dest='console_command', action='append', default=[],
                      metavar='LINE', help='console command to run (repeatable)')
  parser.add_argument('--command-file', action='append', default=[], metavar='FILE',
                      help='read console commands from FILE (repeatable; - = stdin)')
  parser.add_argument('--process', metavar='SPEC',
                      help='target process: pid, #index (1-based), full name or substring')
  parser.add_argument('--first', action='store_true',
                      help='use the first process when several match (default: prefer the main process)')
  if list_processes:
    parser.add_argument('--list-processes', action='store_true',
                        help='list the target Java processes and exit')
  parser.add_argument('--connect-timeout', type=float, default=20.0,
                      help='seconds to wait for the app_agent RPC endpoint (default: 20)')
  parser.add_argument('--verbose', action='store_true',
                      help='show the RPC request/response log')
  parser.add_argument('--fail-fast', action='store_true',
                      help='stop a console batch at the first failing command')
  parser.add_argument('--timing', action='store_true',
                      help='append the RPC round-trip time to console results')
  parser.add_argument('--transcript', metavar='FILE',
                      help='write the console transcript (stdout/stderr) to FILE')
  parser.add_argument('--transcript-append', action='store_true',
                      help='append to --transcript instead of overwriting it')
  parser.add_argument('--events', metavar='FILE',
                      help='append broadcast events as JSON Lines to FILE')
  parser.add_argument('--no-history', action='store_true',
                      help='do not read/write ~/.albatross/console_history')
  parser.add_argument('--no-auto-reconnect', dest='auto_reconnect', action='store_false',
                      default=True, help='do not reconnect automatically when the app restarts')
  parser.add_argument('--retry-unsafe', action='store_true',
                      help='also retry mutating calls after an automatic reconnect')
  parser.add_argument('--subscribe', action='store_true',
                      help='subscribe to app broadcasts and print them as events')
  parser.add_argument('--keep-forward', action='store_true',
                      help='keep the adb forward after exit (reused by the next run)')
  parser.add_argument('--lock', action='store_true',
                      help='acquire the device with script/device_lock.sh (multi-session safety)')
  parser.add_argument('--lock-purpose', default='albatross CLI',
                      help='purpose recorded in the device lock (default: albatross CLI)')
  parser.add_argument('--lock-expect', default='30m',
                      help='expected lock duration (default: 30m)')
  parser.add_argument('--lock-owner', help='lock owner id (default: cli:<pid>)')
  parser.add_argument('--json', action='store_true',
                      help='JSON Lines output (JSON result; console events as JSON Lines)')


def _cmd_config(args) -> int:
  action = getattr(args, 'action', 'show') or 'show'
  path = Configuration.config_path
  if action == 'path':
    if args.json:
      print(_json({'command': 'config', 'path': path}, ensure_ascii=False))
    else:
      print(path)
    return 0
  if action == 'show':
    config = Configuration.config
    if args.json:
      print(_json({'command': 'config', 'path': path, 'config': config},
                       ensure_ascii=False, indent=2, sort_keys=True))
    else:
      print(f'path: {path}')
      print(toml.dumps(config))
    return 0
  if action != 'set':
    print(f'albatross: error: unknown config action {action!r}', file=sys.stderr)
    return 2
  if not args.key or args.value is None:
    print('albatross: error: config set requires KEY VALUE', file=sys.stderr)
    return 2
  config = dict(Configuration.config)
  try:
    parsed = toml.loads('value = ' + args.value)
    value = parsed['value']
  except Exception:
    value = args.value
  config[args.key] = value
  backup = path + '.bak'
  try:
    if os.path.isfile(path):
      shutil.copy2(path, backup)
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fp:
      toml.dump(config, fp)
  except OSError as exc:
    print(f'albatross: error: cannot write {path}: {exc}', file=sys.stderr)
    return 1
  if args.json:
    print(_json({'command': 'config', 'ok': True, 'path': path,
                      'key': args.key, 'value': value}, ensure_ascii=False))
  else:
    print(f'{args.key} = {value!r} ({path})')
  return 0


def _cmd_cmodule_lint(args) -> int:
  """主机侧 CModule 语法/类型自检（不需要设备），AI 上设备前的第一道闸门。"""
  from .cmodule_check import LintEnvironmentError, lint_files
  try:
    report = lint_files(args.sources, arch=args.arch, api=args.api,
                        strict=args.strict, analyze=args.analyze)
  except LintEnvironmentError as exc:
    if args.json:
      print(_json({'ok': False, 'error': str(exc), 'environment': True}, ensure_ascii=False))
    else:
      print(f'albatross: error: {exc}', file=sys.stderr)
    return 2
  except ValueError as exc:
    print(f'albatross: error: {exc}', file=sys.stderr)
    return 2
  if args.json:
    print(report.json())
  else:
    for item in report.files:
      if item.output:
        print(item.output)
      state = '通过(架构语法/类型检查)' if item.ok else f'未通过(rc={item.returncode})'
      print(f'cmodule lint: {item.label} {state}')
    if not report.ok:
      print('cmodule lint: 有脚本未通过 —— 修完再上设备; 设备端 tcc 只兜隐式声明那类错。',
            file=sys.stderr)
    else:
      print('cmodule lint: 全部通过。注意: 符号可解析性(未定义符号)由设备端 tcc 决定, '
            '有设备时用 `albatross cmodule compile` 真编译, 内置面用 cmodule_capabilities 查。')
  return 0 if report.ok else 1


def _cmd_cmodule_compile(args) -> int:
  """设备根服务 fork 真编译（不注入 app），AI 上设备前的第二道闸门。"""
  if args.source == '-':
    source = sys.stdin.read()
  else:
    if not os.path.exists(args.source):
      print(f'albatross: error: file not found: {args.source}', file=sys.stderr)
      return 2
    with open(args.source, 'r', encoding='utf-8') as f:
      source = f.read()
  from .device import get_device_manager
  try:
    # 客户端库默认把 request/response 协议调试行 print 到 stdout（RpcClient.rpc_log
    # = print，连接握手期就打），会污染本命令的输出契约（stdout 只有结果行 /
    # 一个 JSON 对象）——交互全程把 stdout 指到 stderr（print 动态解析 sys.stdout，
    # connect 期同样被覆盖），结果打印在恢复后进行。
    with contextlib.redirect_stdout(sys.stderr):
      device = get_device_manager().get_devices(args.device)
      client = device.client
      result = client.cmodule_compile_check(source, options=args.options)
  except Exception as exc:
    message = str(exc)
    # 老根服务不认识 cmodule_compile_check（API 表协商失败/NO_HANDLE）——指路升级
    if 'cmodule_compile_check' in message:
      message += ' (根服务版本过旧: 先部署新 resource/ 重启根服务, 再跑本命令)'
    if args.json:
      event = _error_event('cmodule-compile', exc)
      event['error'] = message
      print(_json(event, ensure_ascii=False))
    else:
      print(f'albatross: error: {message}', file=sys.stderr)
    return _exit_code(exc)
  if args.json:
    print(_json({'ok': result.ok, 'handle': result.handle, 'error': result.error},
                     ensure_ascii=False))
  elif result.ok:
    print(f'handle={result.handle} (编译通过; 句柄不可用 —— 模块随编译子进程消亡, '
          '要常驻用目标进程内 cmodule_compile)')
  else:
    print(result.error)
  return 0 if result.ok else 1


def _cmd_completion(args) -> int:
  commands = ('doctor build-info resources unpack-resources build-plugin inject rpc config completion '
              'plugin repo cmodule')
  common = ('--json --device --process --first --interactive --no-interactive '
            '--command --command-file --connect-timeout --verbose --fail-fast '
            '--timing --transcript --events --no-auto-reconnect --retry-unsafe '
            '--subscribe --keep-forward --lock')
  if args.shell == 'bash':
    print(f'''_albatross() {{
  local cur="${{COMP_WORDS[COMP_CWORD]}}"
  if [ "$COMP_CWORD" -eq 1 ]; then
    COMPREPLY=( $(compgen -W "{commands}" -- "$cur") )
  else
    COMPREPLY=( $(compgen -W "{common}" -- "$cur") )
  fi
}}
complete -F _albatross albatross''')
    return 0
  print(f'''#compdef albatross
_albatross() {{
  _arguments '1:command:({commands.replace(' ', ' ')})' '*:option:({common})'
}}
_albatross "$@"''')
  return 0


def _add_plugin_build_options(parser, *, include_namespace=True):
  """javac/d8 options shared by build-plugin and source-dir injection.

  include_namespace=False 用于 `inject`：那里 `--namespace` 的语义是"本次注入的
  框架命名空间"，插件源码始终按 resource 的命名空间编译，改名只发生在推送前的
  dex 重建这一步（单一改写路径）。
  """
  parser.add_argument('--classpath', action='append', default=[], metavar='PATH',
                      help='extra .jar/.aar/directory for javac (repeatable, PATH1%sPATH2 accepted)' % os.pathsep)
  parser.add_argument('--resource', help='resource directory with jar/*.aar (default: resolved payload)')
  parser.add_argument('--no-resource-jars', action='store_true',
                      help='do not add the resource AARs to the classpath')
  parser.add_argument('--framework-source', action='append', default=[], metavar='PATH',
                      help='framework source file/directory providing AlbatrossPlugin (repeatable)')
  parser.add_argument('--min-api', type=int, default=26, help='d8 --min-api (default: 26)')
  parser.add_argument('--debug', action='store_true', help='keep debug info in the dex')
  parser.add_argument('--java-version', type=int, default=8,
                      help='javac -source/-target base level (default: 8); Gradle modules '
                           'compiled by the build keep their own sourceCompatibility')
  parser.add_argument('--android-sdk', help='Android SDK root (default: ANDROID_SDK_ROOT/ANDROID_HOME/local.properties)')
  parser.add_argument('--android-platform', help='platform directory name, e.g. android-35 (default: highest)')
  parser.add_argument('--build-tools', help='build-tools version containing d8 (default: highest)')
  parser.add_argument('--android-jar', help='explicit android.jar')
  parser.add_argument('--javac', help='explicit javac executable')
  parser.add_argument('--d8', help='explicit d8 executable')
  parser.add_argument('--java-home', help='JDK home used for javac/d8')
  parser.add_argument('--no-gradle-deps', action='store_true',
                      help='do not compile project(...) dependencies found in build.gradle(.kts)')
  parser.add_argument('--gradle-settings', metavar='PATH',
                      help='settings.gradle(.kts) used to resolve project(...) dependencies '
                           '(default: nearest one above the plugin module)')
  parser.add_argument('--keep-intermediate', action='store_true',
                      help='keep the generated classes/jar/work directory')
  if include_namespace:
    parser.add_argument('--namespace', metavar='PKG',
                        help='target framework package namespace (default: Configuration.namespace, '
                             'usually qing.albatross). Plugin sources keep writing qing.albatross; '
                             'the prefix is rewritten before javac for namespaced releases.')


def _plugin_source_from_args(args, path=None, *, use_cache=None, include_namespace=True):
  """Build a PluginSource when the path points at Java sources, else None."""
  from .plugin_source import PluginSource, is_plugin_source
  target = path if path is not None else getattr(args, 'plugin', None)
  if not target or not is_plugin_source(target):
    return None
  if use_cache is None:
    # Cache by default everywhere; `--no-cache` (and `--rebuild`) opt out.
    use_cache = not getattr(args, 'no_cache', False)
  return PluginSource(
    path=target,
    plugin_class=getattr(args, 'plugin_class', None),
    classpath=tuple(getattr(args, 'classpath', ()) or ()),
    resource_dir=getattr(args, 'resource', None),
    framework_sources=tuple(getattr(args, 'framework_source', ()) or ()),
    min_api=getattr(args, 'min_api', 26),
    java_version=getattr(args, 'java_version', 8),
    debug=getattr(args, 'debug', False),
    use_resource_jars=not getattr(args, 'no_resource_jars', False),
    use_cache=use_cache,
    rebuild=getattr(args, 'rebuild', False),
    cwd=os.getcwd(),
    android_sdk=getattr(args, 'android_sdk', None),
    android_platform=getattr(args, 'android_platform', None),
    build_tools=getattr(args, 'build_tools', None),
    android_jar=getattr(args, 'android_jar', None),
    javac=getattr(args, 'javac', None),
    d8=getattr(args, 'd8', None),
    java_home=getattr(args, 'java_home', None),
    keep_intermediate=getattr(args, 'keep_intermediate', False),
    write_metadata=not getattr(args, 'no_metadata', False),
    require_plugin_class=getattr(args, 'require_plugin_class', False),
    use_gradle_deps=not getattr(args, 'no_gradle_deps', False),
    gradle_settings=getattr(args, 'gradle_settings', None),
    namespace=getattr(args, 'namespace', None) if include_namespace else None,
  )


def build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(
    prog='albatross',
    description='Albatross Android hook framework host client (payload: jniLibs + agent dex).',
    epilog='exit codes: 0 ok / 1 runtime failure / 2 usage or process selection / '
           '3 device busy / 4 no process or not injected / 6 device offline',
    formatter_class=argparse.RawDescriptionHelpFormatter,
  )
  parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
  sub = parser.add_subparsers(dest='command')

  doctor = sub.add_parser('doctor', help='check the install: payload, config, adb and devices')
  doctor.add_argument('--json', action='store_true', help='machine-readable output')
  doctor.add_argument('--no-adb', action='store_true', help='skip adb/device probes (offline check)')
  doctor.add_argument('--devices', action='store_true',
                      help='also probe sdk/abi/model/root for every online device')
  doctor.set_defaults(func=_cmd_doctor)

  build_info = sub.add_parser(
    'build-info', help='show the git/payload provenance embedded in this wheel')
  build_info.add_argument('--json', action='store_true', help='machine-readable output')
  build_info.set_defaults(func=_cmd_build_info)

  payload = sub.add_parser('resources', help='show the resolved resource directory and validate it')
  payload.add_argument('directory', nargs='?',
                       help='validate this directory instead of the resolved payload')
  payload.add_argument('--json', action='store_true', help='machine-readable output')
  payload.set_defaults(func=_cmd_resources)

  unpack = sub.add_parser('unpack-resources', help='copy the bundled payload to a directory')
  unpack.add_argument('destination', help='target directory (created if missing)')
  unpack.add_argument('--force', action='store_true', help='allow writing into a non-empty directory')
  unpack.set_defaults(func=_cmd_unpack)

  build = sub.add_parser('build-plugin', help='compile a Java plugin to a bare dex (javac + d8)')
  build.add_argument('source', help='.java file, source directory, .jar/.apk/.zip or .dex')
  build.add_argument('-o', '--output', help='output dex file or directory (default: next to the source)')
  _add_plugin_build_options(build)
  build.add_argument('--plugin-class',
                     help='explicit plugin entry class (default: detect from classes/manifest)')
  build.add_argument('--cache', action='store_true',
                     help='reuse a content-addressed dex (default; kept for compatibility)')
  build.add_argument('--no-cache', action='store_true',
                     help='always compile instead of reusing the content cache')
  build.add_argument('--rebuild', action='store_true',
                     help='force a rebuild even when the cached dex is up to date')
  build.add_argument('--no-metadata', action='store_true',
                     help='do not write <output>.json (plugin class metadata used by inject)')
  build.add_argument('--require-plugin-class', action='store_true',
                     help='fail when no AlbatrossPlugin entry class can be detected')
  build.add_argument('--dry-run', action='store_true', help='print the resolved commands without building')
  build.add_argument('--json', action='store_true', help='machine-readable output')
  build.set_defaults(func=_cmd_build_plugin)

  plugin = sub.add_parser(
    'plugin', help='install, inspect and publish plugins (local store + repositories)')
  plugin_sub = plugin.add_subparsers(dest='plugin_command', required=True)

  plugin_list = plugin_sub.add_parser(
    'list', help='list installed plugins (and repository versions)')
  plugin_list.add_argument('--available', action='store_true',
                          help='query the configured repositories too')
  plugin_list.add_argument('--repo', help='only show plugins from this repository')
  plugin_list.add_argument('--offline', action='store_true',
                          help='use cached repository indexes only')
  plugin_list.add_argument('--refresh', action='store_true',
                          help='force a repository index refresh')
  plugin_list.add_argument('--json', action='store_true', help='machine-readable output')
  plugin_list.set_defaults(func=_cmd_plugin_list)

  plugin_info = plugin_sub.add_parser(
    'info', help='show installed and available versions of a plugin')
  plugin_info.add_argument('spec', help='NAME or NAME@VERSION')
  plugin_info.add_argument('--repo', help='only query this repository')
  plugin_info.add_argument('--offline', action='store_true')
  plugin_info.add_argument('--refresh', action='store_true')
  plugin_info.add_argument('--json', action='store_true', help='machine-readable output')
  plugin_info.set_defaults(func=_cmd_plugin_info)

  plugin_install = plugin_sub.add_parser(
    'install', help='install a plugin bundle, a local dir/source tree, a .dex/.apk, '
                    'or from a URL/git/repository')
  plugin_install.add_argument(
    'target', help='NAME[@VERSION], a bundle .zip, a plugin directory (plugin.json), '
                   'a Java source directory/module, a .dex/.apk, or a bundle/repo/git URL')
  plugin_install.add_argument('--name',
                              help='plugin name for a source dir/dex (default: its file name)')
  plugin_install.add_argument('--version',
                              help='plugin version for a source dir/dex (default: 1.0.0)')
  plugin_install.add_argument('--plugin-class',
                              help='plugin entry class (default: detected from the build/sidecar)')
  plugin_install.add_argument('--description',
                              help='description (default: plugin_description from AndroidManifest)')
  plugin_install.add_argument('--author',
                              help='author (default: plugin_author from AndroidManifest)')
  plugin_install.add_argument('--support',
                              help='supported-app restriction '
                                   '(default: plugin_support from AndroidManifest)')
  plugin_install.add_argument('--repo', help='install from this repository only')
  plugin_install.add_argument('--force', action='store_true',
                              help='replace an installed version with different contents')
  plugin_install.add_argument('--ref',
                              help='git branch/tag/commit (also accepted as URL#ref)')
  plugin_install.add_argument('--path',
                              help='subdirectory containing the plugin (git/archive sources)')
  plugin_install.add_argument('--offline', action='store_true')
  plugin_install.add_argument('--refresh', action='store_true')
  plugin_install.add_argument('--timeout', type=float, default=30.0,
                              help='network timeout in seconds (default: 30)')
  _add_plugin_build_options(plugin_install)
  plugin_install.add_argument('--rebuild', action='store_true',
                              help='source dir: force a rebuild instead of reusing the cached dex')
  plugin_install.add_argument('--no-cache', action='store_true',
                              help='source dir: always rebuild (same storage, no cache hit)')
  plugin_install.add_argument('--json', action='store_true', help='machine-readable output')
  plugin_install.set_defaults(func=_cmd_plugin_install)

  plugin_uninstall = plugin_sub.add_parser(
    'uninstall', help='remove an installed plugin version')
  plugin_uninstall.add_argument('spec', help='NAME or NAME@VERSION')
  plugin_uninstall.add_argument('--all', action='store_true',
                                help='remove every installed version')
  plugin_uninstall.add_argument('--json', action='store_true', help='machine-readable output')
  plugin_uninstall.set_defaults(func=_cmd_plugin_uninstall)

  plugin_publish = plugin_sub.add_parser(
    'publish', help='build a bundle into a static repository and update index.json')
  plugin_publish.add_argument('source', nargs='?',
                              help='Java source dir/.java, .dex or .apk')
  plugin_publish.add_argument('--name', required=True, help='plugin name used for install/inject')
  plugin_publish.add_argument('--version', required=True)
  plugin_publish.add_argument('--repo', required=True, metavar='DIR',
                              help='repository directory (created if missing)')
  plugin_publish.add_argument('--dex', help='prebuilt plugin dex')
  plugin_publish.add_argument('--apk', help='prebuilt plugin APK')
  plugin_publish.add_argument('--lib', action='append', default=[], metavar='[ABI:]PATH',
                              help='native library to ship (repeatable)')
  plugin_publish.add_argument('--plugin-class',
                              help='plugin entry class (default: detect from the build)')
  plugin_publish.add_argument('--description', default='')
  plugin_publish.add_argument('--author', default='')
  plugin_publish.add_argument('--targets',
                              help='comma/space separated default target packages')
  plugin_publish.add_argument('--support', default='',
                              help='supported-app restriction stored in the bundle')
  _add_plugin_build_options(plugin_publish)
  plugin_publish.add_argument('--rebuild', action='store_true',
                              help='source build: force a rebuild instead of the cached dex')
  plugin_publish.add_argument('--bundle-url', metavar='URL',
                              help='index-only publish: point at an externally hosted bundle '
                                   '(http/https/file) instead of copying the zip into the repo')
  plugin_publish.add_argument('--bundle-out', metavar='PATH',
                              help='with --bundle-url: where to write the built zip to upload '
                                   '(default: ./<name>-<version>.zip)')
  plugin_publish.add_argument('--dry-run', action='store_true',
                              help='build into a temp dir without touching the repository')
  plugin_publish.add_argument('--json', action='store_true', help='machine-readable output')
  plugin_publish.set_defaults(func=_cmd_plugin_publish)

  repo = sub.add_parser('repo', help='manage plugin repository sources')
  repo_sub = repo.add_subparsers(dest='repo_command', required=True)
  repo_list = repo_sub.add_parser('list', help='list configured repositories')
  repo_list.add_argument('--offline', action='store_true',
                         help='use cached repository indexes only')
  repo_list.add_argument('--json', action='store_true', help='machine-readable output')
  repo_list.set_defaults(func=_cmd_repo_list)
  repo_add = repo_sub.add_parser('add', help='add or replace a repository')
  repo_add.add_argument('name')
  repo_add.add_argument('url', help='index.json URL, repository directory or file:// URL')
  repo_add.add_argument('--priority', type=int, default=0,
                        help='higher priority wins when two repositories provide a name')
  repo_add.add_argument('--json', action='store_true', help='machine-readable output')
  repo_add.set_defaults(func=_cmd_repo_add)
  repo_remove = repo_sub.add_parser('remove', help='remove a configured repository')
  repo_remove.add_argument('name')
  repo_remove.add_argument('--json', action='store_true', help='machine-readable output')
  repo_remove.set_defaults(func=_cmd_repo_remove)
  repo_refresh = repo_sub.add_parser('refresh', help='refresh cached repository indexes')
  repo_refresh.add_argument('name', nargs='?')
  repo_refresh.add_argument('--json', action='store_true', help='machine-readable output')
  repo_refresh.set_defaults(func=_cmd_repo_refresh)

  cmodule = sub.add_parser(
    'cmodule', help='CModule script checks: host lint (offline) / device compile (root server)')
  cmodule_sub = cmodule.add_subparsers(dest='cmodule_command', required=True)
  cmodule_lint = cmodule_sub.add_parser(
    'lint', help='host-side syntax/type check with the same virtual headers as device tcc '
                 '(no device needed; run this BEFORE deploying)')
  cmodule_lint.add_argument('sources', nargs='+',
                            help='C source files (repeatable); "-" reads stdin (extract the '
                                 'Java string literal from a plugin first)')
  cmodule_lint.add_argument('--arch', choices=('arm64', 'arm', 'i386', 'x86_64'), default='arm64',
                            help='target arch (default: arm64; match the target device, '
                                 '32-bit apps differ in pointer width)')
  cmodule_lint.add_argument('--api', type=int, default=24,
                            help='target Android API level (default: 24)')
  cmodule_lint.add_argument('--strict', action='store_true',
                            help='treat warnings as errors (-Werror)')
  cmodule_lint.add_argument('--analyze', action='store_true',
                            help='run clang static analysis after the syntax check (slower)')
  cmodule_lint.add_argument('--json', action='store_true', help='machine-readable output')
  cmodule_lint.set_defaults(func=_cmd_cmodule_lint)
  cmodule_compile = cmodule_sub.add_parser(
    'compile', help='device-side true tcc compile via the root server (forks a child; '
                    'does NOT inject any app; catches unresolved symbols that lint cannot)')
  cmodule_compile.add_argument('source', help='C source file, or "-" to read stdin')
  cmodule_compile.add_argument('-s', '--device',
                               help='device serial (default: first online device)')
  cmodule_compile.add_argument('--options', help='extra tcc compile options')
  cmodule_compile.add_argument('--json', action='store_true', help='machine-readable output')
  cmodule_compile.set_defaults(func=_cmd_cmodule_compile)

  inject = sub.add_parser(
    'inject',
    help='inject the app_agent (and an optional plugin dex) into an app (attach or launch)')
  inject.add_argument('target', nargs='?', help='target package name (omit when using --pid)')
  inject.add_argument('--plugin', help='plugin dex/APK/JAR, a Java source file/directory '
                                      '(compiled automatically), or an installed plugin '
                                      'name/name@version (see `albatross plugin install`); '
                                      'omit to inject the app_agent only')
  inject.add_argument('--plugin-class',
                      help='plugin entry class, e.g. qing.albatross.plugin.app.DemoPlugin '
                           '(optional for source paths and <plugin>.json metadata)')
  inject.add_argument('--mode', choices=('attach', 'launch'), default='attach',
                      help='attach to running processes or cold-start via system_server (default: attach)')
  inject.add_argument('--pid', type=int, help='attach to this pid instead of the package')
  inject.add_argument('--plugin-lib', help='plugin native library (.so)')
  inject.add_argument('--plugin-params', help='parameter string passed to the plugin')
  inject.add_argument('--plugin-flags', type=int, default=0, help='plugin flags')
  _add_plugin_build_options(inject, include_namespace=False)
  inject.add_argument('--rebuild', action='store_true',
                      help='source dir: force a rebuild instead of reusing the cached dex')
  inject.add_argument('--no-cache', action='store_true',
                      help='source dir: always rebuild (same storage, no cache hit)')
  inject.add_argument('--restart', action='store_true',
                      help='attach mode: stop and start the app before attaching')
  inject.add_argument('--reload', action='store_true',
                      help='attach mode: reload the plugin in the running processes '
                           '(unload the old dex, then load the newly pushed one; Java '
                           'annotation hooks are restored, the process is NOT restarted). '
                           'agent dex / native lib changes still need --restart')
  inject.add_argument('--start-wait', type=float, default=3.0,
                      help='seconds to wait after --restart before attaching (default: 3)')
  inject.add_argument('--activity',
                      help='launch mode (agent only): explicit activity class, '
                           'default: resolve the package main activity')
  inject.add_argument('--processes',
                      help='launch mode: only intercept processes matching this spec (comma separated; '
                           'main = default process, :remote / remote = sub-process suffix, full name or '
                           'glob with * ?, !token to exclude; default: all processes of the uid)')
  inject.add_argument('--component-types',
                      help='launch mode: only intercept launches triggered by these component types '
                           '(activity/service/broadcast/provider/restart/...; comma separated, !token to '
                           'exclude). NOTE: the type is the reason the PROCESS was created, not every '
                           'component start; a filtered-out process is not re-injected when another '
                           'component starts later, and restart always passes the type check')
  inject.add_argument('-s', '--device', help='device serial (default: first online device)')
  inject.add_argument('--allow-failures', action='store_true',
                      help='return 0 even if no process loaded the plugin')
  inject.add_argument('--skip-class-check', action='store_true',
                      help='do not verify that --plugin-class exists in the dex')
  inject.add_argument('--namespace',
                      help='framework Java package namespace for THIS injection, e.g. kq7m.zz9pr2 '
                           '(the host rewrites app_agent.dex + the plugin dex before pushing; '
                           'system_server.dex is not affected). Default: keep the namespace recorded '
                           'on the device (falls back to the resource namespace)')
  inject.add_argument('--random-namespace', action='store_true',
                      help='pick a fresh random namespace for this injection (rebuild + push a '
                           'renamed app_agent.dex and plugin dex); cannot be combined with '
                           '--reload (the agent is fixed once a process loaded it)')
  inject.add_argument('--namespace-seed',
                      help='seed for --random-namespace (reproducible namespace)')
  _add_console_options(inject)
  inject.add_argument('--dry-run', action='store_true',
                      help='validate and print the plan without touching a device')
  inject.set_defaults(func=_cmd_inject)

  namespace = sub.add_parser(
    'namespace',
    help='show/set/random/reset the framework namespace of the app agent on a device '
         '(this is the default namespace for the next injection)')
  ns_sub = namespace.add_subparsers(dest='namespace_command')
  ns_show = ns_sub.add_parser(
    'show', help='show the recorded namespace + whether the device dex matches the payload rebuild')
  ns_show.add_argument('--package',
                       help='also report the namespace each running process of this package '
                            'actually loaded (via the in-process RPC)')
  ns_set = ns_sub.add_parser(
    'set', help='rebuild+push the app agent dex for NS and record it (running processes unaffected)')
  ns_set.add_argument('namespace_value', metavar='NS')
  ns_random = ns_sub.add_parser('random', help='pick a random namespace and set it')
  ns_random.add_argument('--seed', help='seed for the random namespace (reproducible)')
  ns_sub.add_parser('reset', help='go back to the namespace the resource payload was built with')
  ns_map = ns_sub.add_parser(
    'map', help='print/decode the deterministic class-name map (no device needed)')
  ns_map.add_argument('--namespace', metavar='NS',
                      help='namespace (default: the payload namespace)')
  ns_map_modes = ns_map.add_mutually_exclusive_group()
  ns_map_modes.add_argument('--encode', metavar='CLASS',
                            help='canonical framework FQCN -> mapped class name')
  ns_map_modes.add_argument('--decode', metavar='CLASS',
                            help='mapped class name -> canonical class name')
  ns_map.add_argument('--json', action='store_true', help='machine-readable output')
  ns_map.set_defaults(func=_cmd_namespace_map)
  ns_cache = ns_sub.add_parser(
    'cache', help='inspect/clear the host-side cache of rebuilt dex files (no device needed)')
  ns_cache_sub = ns_cache.add_subparsers(dest='cache_command')
  ns_cache_list = ns_cache_sub.add_parser('list', help='list cached entries (target/kind/size/pinned)')
  ns_cache_clear = ns_cache_sub.add_parser(
    'clear', help='delete cached entries (--target NS or --all); the next set rebuilds them')
  ns_cache_scope = ns_cache_clear.add_mutually_exclusive_group()
  ns_cache_scope.add_argument('--target', metavar='NS',
                              help='only clear entries for this target namespace')
  ns_cache_scope.add_argument('--all', action='store_true',
                              help='clear every cached entry (including device-pinned ones)')
  for _parser in (ns_cache, ns_cache_list, ns_cache_clear):
    _parser.add_argument('--json', action='store_true', help='machine-readable output')
    _parser.set_defaults(func=_cmd_namespace_cache)
  for _parser in (namespace, ns_show, ns_set, ns_random,
                  ns_sub.choices['reset']):
    _parser.add_argument('-s', '--device', help='device serial (default: first online device)')
    _parser.add_argument('--json', action='store_true', help='machine-readable output')
    _parser.add_argument('--verbose', action='store_true', help='show the RPC request/response log')
    _parser.add_argument('--lock', action='store_true',
                         help='acquire the device with script/device_lock.sh (multi-session safety)')
    _parser.set_defaults(func=_cmd_namespace, lock_purpose='albatross CLI (namespace)')

  rpc = sub.add_parser('rpc', help='connect to an already-injected app and run RPC commands')
  rpc.add_argument('target', nargs='?', help='target package name (omit when using --pid)')
  rpc.add_argument('--pid', type=int, help='connect to this pid instead of the package')
  rpc.add_argument('--inject-if-needed', action='store_true',
                    help='inject the app_agent first when the process is not injected yet')
  rpc.add_argument('-s', '--device', help='device serial (default: first online device)')
  _add_console_options(rpc, list_processes=True)
  rpc.set_defaults(func=_cmd_rpc)

  config = sub.add_parser('config', help='show or edit the albatross client config')
  config.add_argument('action', nargs='?', choices=('show', 'path', 'set'), default='show')
  config.add_argument('key', nargs='?', help='config key for `config set`')
  config.add_argument('value', nargs='?', help='TOML value for `config set` (bare text is a string)')
  config.add_argument('--json', action='store_true', help='machine-readable output')
  config.set_defaults(func=_cmd_config)

  completion = sub.add_parser('completion', help='print a bash/zsh completion script')
  completion.add_argument('shell', choices=('bash', 'zsh'))
  completion.set_defaults(func=_cmd_completion)

  return parser


def _exit_code(exc) -> int:
  code = getattr(exc, 'code', None)
  if code in ('no_process', 'not_injected'):
    return 4
  if code in ('ambiguous_process', 'process_not_found', 'device_lock_missing', 'usage',
              'plugin_not_found', 'plugin_conflict'):
    return 2
  # A lost heartbeat means another session may own the device now: it is a
  # busy condition, not "the target has no agent".
  if code in ('device_busy', 'device_lock_lost'):
    return 3
  if code == 'device_offline':
    return 6
  return 1


def _error_event(command, exc):
  event = {'ok': False, 'command': command, 'error': str(exc)}
  code = getattr(exc, 'code', None)
  if code:
    event['code'] = code
  detail = getattr(exc, 'detail', None)
  if detail:
    event['detail'] = detail
  failures = getattr(exc, 'failures', None)
  if failures:
    event['failures'] = failures
  processes = getattr(exc, 'processes', None)
  if processes:
    event['processes'] = [item.to_dict() if hasattr(item, 'to_dict') else item
                          for item in processes]
  return event


def _command_from_argv(argv) -> str | None:
  for index, token in enumerate(argv):
    if token in ('doctor', 'resources', 'unpack-resources', 'build-plugin', 'inject', 'rpc',
                 'config', 'completion', 'plugin', 'repo', 'cmodule'):
      if token in ('plugin', 'repo', 'cmodule') and index + 1 < len(argv):
        subcommand = argv[index + 1]
        if not subcommand.startswith('-'):
          return f'{token} {subcommand}'
      return token
  return None


def main(argv=None) -> int:
  parser = build_parser()
  argv_list = list(sys.argv[1:] if argv is None else argv)
  json_requested = '--json' in argv_list
  captured = io.StringIO()
  try:
    with contextlib.redirect_stderr(captured):
      args = parser.parse_args(argv_list)
  except SystemExit as exc:
    text = captured.getvalue()
    status = exc.code if isinstance(exc.code, int) else 1
    if status:
      if json_requested:
        message = text.strip().splitlines()[-1] if text.strip() else 'invalid arguments'
        print(_json({'ok': False, 'command': _command_from_argv(argv_list),
                          'code': 'usage', 'error': message}, ensure_ascii=False))
      if text:
        sys.stderr.write(text)
    elif text:
      sys.stderr.write(text)
    return status
  if not getattr(args, 'command', None):
    parser.print_help()
    return 0
  try:
    return args.func(args)
  except AttachFailed as exc:
    if getattr(args, 'json', False):
      print(_json(_error_event(getattr(args, 'command', None), exc),
                       ensure_ascii=False))
    print(f'albatross: error: {exc}', file=sys.stderr)
    return 1
  except (ResourceNotFound, AlbatrossException) as exc:
    if getattr(args, 'json', False):
      print(_json(_error_event(getattr(args, 'command', None), exc),
                       ensure_ascii=False))
    print(f'albatross: error: {exc}', file=sys.stderr)
    return _exit_code(exc)


if __name__ == '__main__':
  sys.exit(main())
