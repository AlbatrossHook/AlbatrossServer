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
"""Inject a compiled plugin dex into a target app (attach or launch)."""
from __future__ import annotations

import dataclasses
import hashlib
import os
import time
import zipfile
from pathlib import Path

from .exceptions import PluginInjectionError
from .launch_filter import ComponentTypes, normalize as normalize_launch_filter

DEFAULT_START_WAIT = 3.0


@dataclasses.dataclass
class InjectOptions:
  # plugin_dex/plugin_class 为 None 时只注入 app_agent（AppApi 的内置 RPC 可用）。
  plugin_dex: str | None
  plugin_class: str | None
  target: str | None = None
  pid: int | None = None
  mode: str = 'attach'
  plugin_lib: str | None = None
  plugin_params: str | None = None
  plugin_flags: int = 0
  restart: bool = False
  reload: bool = False
  start_wait: float = DEFAULT_START_WAIT
  activity: str | None = None
  # launch 二级过滤（仅 --mode launch）：进程名规格 / 组件类型规格
  processes: str | None = None
  component_types: ComponentTypes = None
  raise_on_fail: bool = True
  check_class: bool = True
  plugin_source: object | None = None
  plugin_class_source: str | None = None
  rebuild: bool = False
  use_cache: bool = True
  # 按次注入命名空间（B 档）：把 framework app_agent.dex + 插件 dex 在推送前
  # 重写到该命名空间。None/random 都不给时沿用 resource/设备记录的命名空间。
  namespace: str | None = None
  random_namespace: bool = False
  namespace_seed: str | None = None


def dex_contains_class(plugin_path, class_name: str) -> bool | None:
  """Return True/False when the dex can be searched, None when unknown.

  The descriptor string (``Lpkg/Class;``) is stored in the dex string table,
  so a byte search is enough; no dex parser is needed.
  """
  descriptor = ('L' + class_name.replace('.', '/') + ';').encode('utf-8')
  path = Path(plugin_path)
  try:
    if zipfile.is_zipfile(path):
      with zipfile.ZipFile(path) as archive:
        dex_entries = [name for name in archive.namelist()
                       if name.startswith('classes') and name.endswith('.dex')]
        if not dex_entries:
          return None
        return any(descriptor in archive.read(name) for name in dex_entries)
    with open(path, 'rb') as fp:
      data = fp.read()
  except OSError:
    return None
  if data[:4] != b'dex\n':
    return None
  return descriptor in data


def _plugin_class_from_sidecar(plugin: Path) -> tuple[str, str]:
  """Resolve the entry class from <plugin>.json written by build-plugin."""
  from .plugin_builder import read_plugin_sidecar
  data = read_plugin_sidecar(plugin)
  classes: list[str] = []
  if data:
    expected = data.get('sha256')
    if isinstance(expected, str) and expected:
      try:
        actual = hashlib.sha256(plugin.read_bytes()).hexdigest()
      except OSError as exc:
        raise PluginInjectionError(f'cannot read {plugin}: {exc}') from exc
      if actual != expected:
        raise PluginInjectionError(
          f'{plugin}.json is stale (dex sha256 changed); rebuild with '
          "'albatross build-plugin' or pass --plugin-class explicitly"
        )
    raw = data.get('plugin_classes')
    if isinstance(raw, list):
      classes = [item.strip() for item in raw if isinstance(item, str) and item.strip()]
    effective = data.get('effective_class')
    if isinstance(effective, str) and effective.strip():
      return effective.strip(), 'sidecar'
    selected = data.get('plugin_class')
    if (isinstance(selected, str) and selected.strip()
        and (not classes or selected.strip() in classes)):
      return selected.strip(), 'sidecar'
  if len(classes) == 1:
    return classes[0], 'sidecar'
  if len(classes) > 1:
    raise PluginInjectionError(
      f'{plugin}.json lists multiple plugin classes: {", ".join(classes)}; '
      'pass --plugin-class explicitly'
    )
  raise PluginInjectionError(
    '--plugin-class is required when --plugin is given; build with '
    f"'albatross build-plugin' (it writes {plugin.name}.json) or pass the fully-qualified class name"
  )


def plan_injection(options: InjectOptions, *, allow_missing_dex: bool = False,
                   allow_missing_class: bool = False) -> dict:
  """Validate an injection request and return a plan (no device needed)."""
  if options.mode not in ('attach', 'launch'):
    raise PluginInjectionError(f'unknown injection mode: {options.mode!r} (use attach or launch)')
  if options.mode == 'launch':
    if options.pid is not None:
      raise PluginInjectionError('--pid cannot be used with --mode launch')
    if not options.target:
      raise PluginInjectionError('a target package is required for --mode launch')
  else:
    if not options.target and options.pid is None:
      raise PluginInjectionError('a target package or --pid is required for --mode attach')
  if options.activity and options.mode != 'launch':
    raise PluginInjectionError('--activity can only be used with --mode launch')
  if options.activity and options.plugin_dex:
    raise PluginInjectionError(
      '--activity is only supported for agent-only launch; a plugin launch uses the launcher activity')

  # launch 二级过滤：只有 launch 模式有意义，且两侧语法都要先在这里校验（fail fast）
  if options.mode != 'launch' and (options.processes or options.component_types):
    raise PluginInjectionError(
      '--processes/--component-types only apply to --mode launch (they filter the launch-intercept '
      'of a cold start, not an attach to a running process)')
  try:
    processes, component_types = normalize_launch_filter(options.processes, options.component_types)
  except ValueError as exc:
    raise PluginInjectionError(str(exc)) from exc
  if options.namespace and options.random_namespace:
    raise PluginInjectionError(
      '--namespace and --random-namespace are mutually exclusive')
  if options.namespace:
    from .dex_namespace import DexNamespaceError, validate_namespace
    try:
      validate_namespace(options.namespace)
    except DexNamespaceError as exc:
      raise PluginInjectionError(str(exc)) from exc
  if options.random_namespace and options.reload:
    raise PluginInjectionError(
      '--reload cannot re-randomize the framework namespace of a running process; '
      'the agent dex is fixed once loaded — use --restart')

  if options.reload:
    if options.mode == 'launch':
      raise PluginInjectionError(
        '--reload only applies to --mode attach: launch always starts a fresh process '
        '(the new plugin dex is used from the first load)')
    if not options.plugin_dex:
      raise PluginInjectionError(
        '--reload requires --plugin (it re-loads a plugin dex in the running processes); '
        'the agent dex/lib cannot be swapped in-process, use --restart instead')

  planned = False
  if options.plugin_dex:
    plugin = Path(options.plugin_dex).expanduser()
    if not plugin.is_file():
      if not allow_missing_dex:
        raise PluginInjectionError(f'plugin dex not found: {options.plugin_dex}')
      planned = True
    plugin_value = str(plugin.resolve())
  else:
    plugin = None
    plugin_value = None

  plugin_class = (options.plugin_class or '').strip() or None
  plugin_class_source = None
  if plugin_class and '/' in plugin_class:
    raise PluginInjectionError(
      f'--plugin-class must be a dotted class name (a.b.C), got {plugin_class!r}'
    )
  if plugin is None:
    for flag, value in (('--plugin-class', plugin_class), ('--plugin-lib', options.plugin_lib),
                        ('--plugin-params', options.plugin_params), ('--plugin-flags', options.plugin_flags)):
      if value:
        raise PluginInjectionError(
          f'{flag} requires --plugin; omit all plugin options to inject the app_agent only')
  elif plugin_class is None:
    if allow_missing_class:
      plugin_class_source = 'planned'
    else:
      plugin_class, plugin_class_source = _plugin_class_from_sidecar(plugin)
  else:
    plugin_class_source = options.plugin_class_source or 'cli'

  if options.plugin_lib:
    plugin_lib = Path(options.plugin_lib).expanduser()
    if not plugin_lib.is_file():
      raise PluginInjectionError(f'plugin native library not found: {options.plugin_lib}')
    plugin_lib_value = str(plugin_lib.resolve())
  else:
    plugin_lib_value = None

  class_check = 'unknown'
  if plugin is not None and options.check_class and not planned:
    found = dex_contains_class(plugin, plugin_class)
    if found is False:
      raise PluginInjectionError(
        f'class {plugin_class} was not found in {plugin}; check --plugin-class, '
        'or pass --skip-class-check if the class name is generated at runtime'
      )
    class_check = 'found' if found else 'unknown'
  elif planned:
    class_check = 'planned'

  return {
    'mode': options.mode,
    'target': options.target,
    'pid': options.pid,
    'agent_only': plugin is None,
    'plugin': plugin_value,
    'plugin_class': plugin_class,
    'plugin_class_source': plugin_class_source,
    'plugin_lib': plugin_lib_value,
    'plugin_params': options.plugin_params,
    'plugin_flags': options.plugin_flags,
    'restart': options.restart,
    'reload': options.reload,
    'start_wait': options.start_wait,
    'activity': options.activity,
    # 注意：不叫 processes —— attach 事件的 processes 字段是「候选进程列表」，
    # 这里用 launch_ 前缀避免机器消费者混淆。
    'launch_processes': processes,
    'launch_component_types': component_types,
    'class_check': class_check,
    'namespace': options.namespace,
    'random_namespace': options.random_namespace,
    'namespace_seed': options.namespace_seed,
  }


def payload_capabilities():
  """(agent_only supported, system_server raw dex) for the resolved payload."""
  try:
    from .common import Configuration
    from . import resources
    root = Configuration.resource_dir
  except Exception:
    return None, None
  try:
    return resources.agent_only_supported(root), resources.system_server_dex_is_raw(root)
  except Exception:
    return None, None


def _capability_error(message: str) -> PluginInjectionError:
  error = PluginInjectionError(message)
  error.code = 'payload_capability'
  return error


def resolve_plugin(options: InjectOptions, *, dry_run: bool = False):
  """Compile a plugin source tree and return (resolved options, prepared)."""
  from .plugin_source import is_plugin_source, prepare_plugin
  source = options.plugin_source
  if source is None and options.plugin_dex and is_plugin_source(options.plugin_dex):
    source = options.plugin_dex
  if source is None:
    return options, None
  prepared = prepare_plugin(
    source, options.plugin_class, dry_run=dry_run,
    rebuild=options.rebuild, use_cache=options.use_cache,
  )
  resolved = dataclasses.replace(
    options,
    plugin_dex=prepared.dex,
    plugin_class=prepared.plugin_class,
    plugin_class_source=prepared.plugin_class_source,
  )
  return resolved, prepared


def inject_plugin(device, options: InjectOptions, *, prepared=None) -> dict:
  """Run the injection and return a result dict with ``ok``/``pids``."""
  if prepared is None:
    options, prepared = resolve_plugin(options)
  plan = plan_injection(options)
  if plan['agent_only']:
    agent_only, _ = payload_capabilities()
    if agent_only is False:
      raise _capability_error(
        'the payload does not support agent-only injection (agent dex has no '
        'no-plugin path); rebuild resource/ from 4.1.0+ (or pass --plugin)')
  if options.mode == 'launch':
    _, system_server_raw = payload_capabilities()
    if system_server_raw is False:
      raise _capability_error(
        'system_server.dex in the payload is an archive; launch needs a raw dex '
        '(merge it with d8, see script/update_resource.py)')
  if not getattr(device, 'is_root', True):
    raise PluginInjectionError(
      'the target device is not rooted; root is required to inject the app_agent'
    )

  # 目标命名空间：显式/随机 > 设备上记录的当前内容 > resource 自带命名空间
  from .injection_namespace import resolve_namespace
  try:
    current_namespace = device.current_agent_namespace()
  except Exception:
    current_namespace = None
  target_namespace = resolve_namespace(plan.get('namespace'),
    random=plan.get('random_namespace'), seed=plan.get('namespace_seed'),
    current=current_namespace)
  serial = getattr(device, 'serial_no', None) or getattr(device, 'device_id', None)
  common = dict(plan)
  common['device'] = serial
  common['namespace'] = target_namespace
  common['resource_namespace'] = None
  try:
    from .injection_namespace import resource_namespace
    common['resource_namespace'] = resource_namespace()
  except Exception:
    pass
  if prepared is not None:
    common['plugin_source'] = prepared.source
    common['plugin_build'] = prepared.to_dict()

  if options.mode == 'launch':
    # launch_fast only registers a rule on the system_server agent; on a fresh
    # server/device that agent must be injected and intercept initialized
    # first (the deprecated launch() does the same explicitly).
    try:
      ready = getattr(device, 'init_plugin_env', True)
    except Exception as exc:
      raise PluginInjectionError(f'failed to initialize the plugin environment: {exc}') from exc
    if not ready:
      raise PluginInjectionError(
        'failed to initialize the plugin environment (agent/dex push, SELinux or '
        'device config); see the device logs'
      )
    system_server = getattr(device, 'system_server_client', None)
    if system_server is not None and hasattr(system_server, 'init_intercept'):
      try:
        intercept = system_server.init_intercept()
      except Exception as exc:
        raise PluginInjectionError(f'failed to initialize system_server interception: {exc}') from exc
      if intercept == 0:
        raise PluginInjectionError(
          'system_server interception initialization failed (returned 0); '
          'check that the deployed system_server agent matches this client'
        )

    device.wake_up()
    if plan['agent_only']:
      # No plugin rule to register: launch() only arms the per-uid launch
      # callback, which injects the app_agent when the process comes up.
      device.launch(options.target, activity=options.activity,
        processes=plan['launch_processes'], component_types=plan['launch_component_types'],
        namespace=target_namespace)
      common.update({'ok': True, 'pids': []})
      return common
    ok = device.launch_fast(
      options.target,
      plan['plugin'],
      plan['plugin_class'],
      plugin_params=options.plugin_params,
      plugin_flags=options.plugin_flags,
      plugin_lib=plan['plugin_lib'],
      processes=plan['launch_processes'],
      component_types=plan['launch_component_types'],
      raise_on_fail=options.raise_on_fail,
      namespace=target_namespace,
    )
    common.update({'ok': bool(ok), 'pids': []})
    return common

  target = options.pid if options.pid is not None else options.target
  if options.restart and options.pid is None:
    device.wake_up()
    device.stop_app(options.target)
    device.start_app(options.target)
    if options.start_wait:
      time.sleep(options.start_wait)
  report = {}
  pids = device.attach(
    target,
    plan['plugin'],
    plan['plugin_class'],
    plugin_lib=plan['plugin_lib'],
    plugin_params=options.plugin_params,
    plugin_flags=options.plugin_flags,
    raise_on_fail=options.raise_on_fail,
    reload=options.reload,
    report=report,
    namespace=target_namespace,
  )
  pids = list(pids or [])
  common.update({'target': target, 'ok': bool(pids), 'pids': pids, 'reload': bool(options.reload)})
  for key in ('reloaded', 'already_loaded', 'agent_stale'):
    if report.get(key):
      common[key] = report[key]
  if report.get('dex_changed'):
    common['dex_changed'] = True
  return common
