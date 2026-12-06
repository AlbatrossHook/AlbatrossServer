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
import hashlib
import ipaddress
import json
import math
import os
import random
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
import zlib
from contextlib import contextmanager
from dataclasses import dataclass

from .agent_version import decide_system_server_restart, read_agent_version, restart_policy_from_env
from .albatross_client import AlbatrossClient, DexLoadResult, InjectFlag, InjectResult, AlbatrossInitFlags, RunTimeISA, \
  SetResult, MountResult
from .common import Configuration, run_shell, lib_origin_name, generate_random_variable_name, \
  generate_app_agent_name, SYSTEM_UID, OUT_TIME_CODE, FAULT_CODE, logger
from .exceptions import DeviceOffline, NoDeviceFound, DeviceNoFindErr, DeviceNotRoot, PackageNotInstalled, DeviceReboot, \
  AttachFailed, PluginInjectionError, SystemServerAgentIncomplete
from .injection_namespace import plan as injection_namespace_plan, \
  app_agent_source_sha256, plugin_plan as injection_plugin_plan, framework_dex_for
from .launch_filter import ComponentTypes, has_filter as has_launch_filter, \
  normalize as normalize_launch_filter
from .plugin import Plugin
from .rpc_client import byte
from .system_server_client import SystemServerClient
from .wrapper import cached_property, cached_class_property


def _prepare_plugin_arg(plugin_dex, plugin_class, *, rebuild=False, use_cache=True):
  """Compile a source dir/.java lazily; prebuilt dex paths pass through."""
  from .plugin_source import is_plugin_source, prepare_plugin
  if not is_plugin_source(plugin_dex):
    return plugin_dex, plugin_class, None
  prepared = prepare_plugin(plugin_dex, plugin_class, rebuild=rebuild, use_cache=use_cache)
  if not prepared.plugin_class:
    raise ValueError(
      'could not determine the plugin entry class; pass plugin_class explicitly '
      'or add AndroidManifest.xml plugin_class metadata'
    )
  return prepared.dex, prepared.plugin_class, prepared


def _plugin_dex_key(plugin):
  """插件在目标设备上的 dex 路径（同 path 的多个 entry 共享一次 unload）。"""
  path = getattr(plugin, 'dex_device_dst', None) or getattr(plugin, 'plugin_dex', None)
  if path:
    return path
  # 测试/手工构造的 SimpleNamespace 可能没有 dex 字段；给一个唯一键，避免把
  # 所有“没有路径”的 entry 误分进同一组。
  return ('plugin-obj', id(plugin))


def _reload_id_by_dex(plugins):
  """reload=True 时每个 dex path 只 unload 一次；优先用已分配 id 的 entry 做代表。

  根服务的 unload_plugin_dex 是按 plugin_id 查到 dex path 后**整包卸载**；单 dex
  多插件时逐个 entry 调一遍会把刚重加的兄弟插件又卸掉，所以调用方必须按 path 分组。
  """
  result = {}
  for plugin in plugins:
    path = _plugin_dex_key(plugin)
    current = result.get(path)
    plugin_id = getattr(plugin, 'plugin_id', None)
    if current is None or (current is not None and current < 0
                           and plugin_id is not None and plugin_id >= 0):
      result[path] = plugin_id
  return result


def _client_supports_plugin_rule_ex(client):
  """根服务是否有带 launch 过滤的 add_plugin_rule_ex（旧服务端没有）。"""
  apis = getattr(client, 'allow_apis', None)
  return bool(apis) and 'add_plugin_rule_ex' in apis


def _add_plugin_rule(client, plugin_id, uid, process, filter_pkg, processes, component_types,
    timeout=None):
  """添加插件规则。

  有扩展 RPC 时总是走扩展入口（空过滤也显式清掉 agent 上的旧过滤）；旧根服务没有该 RPC 时，
  无过滤退回老入口，有过滤则明确报错——不静默按 uid 全量注入。
  """
  extra = {'timeout': timeout} if timeout is not None else {}
  if _client_supports_plugin_rule_ex(client):
    return client.add_plugin_rule_ex(plugin_id, uid, process, filter_pkg, processes,
      component_types, **extra)
  if processes or component_types:
    raise PluginInjectionError(
      'the device root server does not support add_plugin_rule_ex (launch filters); '
      'update albatross_server / the core package first')
  return client.add_plugin_rule(plugin_id, uid, process, **extra)


class DeviceBrand:
  OnePlus = 'OnePlus'
  RealMe = 'realme'
  Aosp = 'Android'
  Google = 'google'
  RedMi = 'Redmi'
  OPPO = 'OPPO'
  Xiaomi = 'Xiaomi'


def _infer_adb_server_port(args, device_id):
  if device_id is not None:
    return adb_server_port_for(device_id)
  if len(args) >= 2 and str(args[0]) in ('connect', 'disconnect'):
    return adb_server_port_for(args[1])
  return AdbConfig.adb_server_ports[0]


def run_adb(*args, device_id=None, server_port=None, **kwargs):
  if server_port is None:
    server_port = _infer_adb_server_port(args, device_id)
  command = [AdbConfig.adb_path, '-P', str(server_port)]
  if device_id is not None:
    command.extend(['-s', str(device_id)])
  command.extend(str(arg) for arg in args)
  return run_shell(command, shell=False, **kwargs)


class AdbErrorCode:
  OK = 'ok'
  TIMEOUT = 'adb_timeout'
  UNAVAILABLE = 'adb_unavailable'
  COMMAND_FAILED = 'adb_command_failed'
  DISCONNECT_FAILED = 'adb_disconnect_failed'
  TCP_UNREACHABLE = 'adb_tcp_unreachable'


@dataclass(frozen=True)
class AdbCommandResult:
  return_code: int
  output: bytes
  error_code: str
  elapsed_ms: float

  @property
  def ok(self):
    return self.error_code == AdbErrorCode.OK and self.return_code == 0


def run_adb_result(*args, device_id=None, server_port=None, **kwargs):
  started = time.monotonic()
  try:
    run_kwargs = dict(kwargs)
    if server_port is not None:
      run_kwargs['server_port'] = server_port
    return_code, output = run_adb(*args, device_id=device_id, **run_kwargs)
  except Exception as exc:
    # Keep callers on the structured error path even if a custom runner or
    # an unexpected subprocess wrapper raises instead of returning FAULT_CODE.
    return AdbCommandResult(
      FAULT_CODE,
      str(exc).encode('utf-8', errors='replace'),
      AdbErrorCode.UNAVAILABLE,
      (time.monotonic() - started) * 1000,
    )
  elapsed_ms = (time.monotonic() - started) * 1000
  if return_code == 0:
    error_code = AdbErrorCode.OK
  elif return_code == OUT_TIME_CODE:
    error_code = AdbErrorCode.TIMEOUT
  elif return_code == FAULT_CODE:
    error_code = AdbErrorCode.UNAVAILABLE
  else:
    error_code = AdbErrorCode.COMMAND_FAILED
  return AdbCommandResult(return_code, output or b'', error_code, elapsed_ms)


def _parse_device_lines(lines, usb_only=False):
  devices = []
  if not lines or 'Error' in lines:
    return devices
  for line in lines[1:]:
    fields = line.strip().split()
    if len(fields) != 2:
      continue
    device_id, status = fields
    if status in ('offline', 'unauthorized'):
      continue
    if usb_only and ('.' in device_id or ':' in device_id):
      continue
    devices.append(device_id)
  return devices


def _list_devices_on_server(server_port, usb_only=False):
  result = run_adb_result('devices', server_port=server_port)
  if not result.ok:
    return result, []
  try:
    lines = result.output.decode('utf-8', errors='replace').splitlines()
    if any(line.strip() == 'Error:' for line in lines):
      return AdbCommandResult(
        result.return_code, result.output, AdbErrorCode.COMMAND_FAILED, result.elapsed_ms,
      ), []
    return result, _parse_device_lines(lines, usb_only=usb_only)
  except (AttributeError, UnicodeError):
    return AdbCommandResult(
      result.return_code, result.output, AdbErrorCode.COMMAND_FAILED, result.elapsed_ms,
    ), []


def list_devices(usb_only=False, server_port=None):
  """Return an adb result and usable ids from one or all configured servers."""
  if server_port is not None:
    return _list_devices_on_server(server_port, usb_only=usb_only)

  ports = AdbConfig.adb_server_ports[:1] if usb_only else AdbConfig.adb_server_ports
  successful_results = []
  first_failure = None
  devices = []
  for port in ports:
    result, server_devices = _list_devices_on_server(port, usb_only=usb_only)
    if result.ok:
      successful_results.append(result)
      for device_id in server_devices:
        if device_id not in devices:
          devices.append(device_id)
    elif first_failure is None:
      first_failure = result

  if not successful_results:
    return first_failure, []
  if len(ports) == 1:
    return successful_results[0], devices
  output = 'List of devices attached\n' + ''.join(
    f'{device_id}\tdevice\n' for device_id in devices
  )
  return AdbCommandResult(
    0,
    output.encode('utf-8'),
    AdbErrorCode.OK,
    sum(result.elapsed_ms for result in successful_results),
  ), devices


def check_socket_port(ip, port):
  try:
    port = int(port)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
      s.settimeout(2)
      result = s.connect_ex((ip, port))
    return result == 0
  except:
    return False


def is_socket_port_open(ip, port):
  return check_socket_port(ip, port)


def parse_tcp_endpoint(endpoint):
  """Return ``(host, port)`` for an adb TCP endpoint, otherwise ``None``."""
  endpoint = str(endpoint or '').strip()
  if not endpoint:
    return None
  if endpoint.startswith('['):
    closing = endpoint.find(']')
    if closing <= 1 or endpoint[closing + 1:closing + 2] != ':':
      return None
    host = endpoint[1:closing]
    port_text = endpoint[closing + 2:]
  else:
    host, separator, port_text = endpoint.rpartition(':')
    if not separator or not host:
      return None
  try:
    port = int(port_text)
  except (TypeError, ValueError):
    return None
  if not 1 <= port <= 65535:
    return None
  return host, port


def normalize_tcp_endpoint(endpoint):
  """Return a stable textual form for hashing an adb TCP endpoint."""
  target = parse_tcp_endpoint(endpoint)
  if target is None:
    return None
  host, port = target
  host = host.strip().lower().rstrip('.')
  try:
    host = ipaddress.ip_address(host).compressed
  except ValueError:
    pass
  if ':' in host:
    host = f'[{host}]'
  return f'{host}:{port}'


def adb_server_port_for(device_id):
  ports = AdbConfig.adb_server_ports
  endpoint = normalize_tcp_endpoint(device_id)
  if endpoint is None:
    return ports[0]
  shard = zlib.crc32(endpoint.encode('utf-8')) % len(ports)
  return ports[shard]


def probe_tcp_endpoint(endpoint, timeout):
  target = parse_tcp_endpoint(endpoint)
  if target is None:
    return None
  try:
    with socket.create_connection(target, timeout=timeout):
      return True
  except (OSError, TypeError, ValueError):
    return False


@contextmanager
def get_available_port():
  """
  安全获取一个可用端口，并在 with 块内保持占用
  退出 with 块后**自动释放**，崩溃也会释放
  """
  temp_sock = None
  try:
    # 创建 socket
    temp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # 端口复用，避免 TIME_WAIT 报错
    temp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # 绑定系统分配的空闲端口（会直接占用，别人无法抢）
    temp_sock.bind(("", 0))
    # 获取端口号
    port = temp_sock.getsockname()[1]
    # 把端口返回给 with 语句使用
    yield port
  finally:
    # 无论是否崩溃、报错、正常退出，都会执行关闭！
    if temp_sock:
      temp_sock.close()


def get_devices():
  return list_devices()[1]


def get_usb_devices():
  return list_devices(usb_only=True)[1]


default_connect_timeout = 5


def _env_positive_int(name, default):
  try:
    value = int(os.environ.get(name, default))
    return value if value > 0 else default
  except (TypeError, ValueError):
    return default


def _env_non_negative_float(name, default):
  try:
    value = float(os.environ.get(name, default))
    return value if value >= 0 else default
  except (TypeError, ValueError):
    return default


def _env_bool(name, default):
  value = os.environ.get(name)
  if value is None:
    return default
  return value.strip().lower() not in ('0', 'false', 'no', 'off')


def _valid_adb_server_port(value):
  try:
    port = int(value)
  except (TypeError, ValueError):
    return None
  return port if 1024 <= port <= 65535 else None


def _env_adb_server_ports():
  configured = os.environ.get('ALBATROSS_ADB_SERVER_PORTS')
  values = configured.split(',') if configured else [os.environ.get('ADB_SERVER_PORT', 5037)]
  ports = []
  for value in values:
    port = _valid_adb_server_port(str(value).strip())
    if port is not None and port not in ports:
      ports.append(port)
  if ports:
    return tuple(ports)
  legacy_port = _valid_adb_server_port(os.environ.get('ADB_SERVER_PORT', 5037))
  return (legacy_port or 5037,)


class AdbConfig(object):
  @cached_class_property
  def adb_server_ports(self):
    return _env_adb_server_ports()

  @cached_class_property
  def adb_connect_enabled(self):
    return _env_bool('ALBATROSS_ADB_CONNECT_ENABLED', True)

  @cached_class_property
  def adb_transport_owner(self):
    return _env_bool('ALBATROSS_ADB_TRANSPORT_OWNER', self.adb_connect_enabled)

  @cached_class_property
  def adb_tcp_probe_enabled(self):
    return _env_bool('ADB_TCP_PROBE_ENABLED', True)

  @cached_class_property
  def adb_tcp_probe_timeout(self):
    return _env_non_negative_float('ADB_TCP_PROBE_TIMEOUT', 0.7)

  @cached_class_property
  def adb_connect_concurrency(self):
    return _env_positive_int('ADB_CONNECT_CONCURRENCY', 4)

  @cached_class_property
  def adb_connect_failure_quarantine(self):
    return _env_non_negative_float('ADB_CONNECT_FAILURE_QUARANTINE', 360)

  @cached_class_property
  def adb_connect_cooldown(self):
    return _env_non_negative_float('ADB_CONNECT_COOLDOWN', 45)

  @cached_class_property
  def adb_connect_recovery_probe_interval(self):
    return _env_non_negative_float('ADB_CONNECT_RECOVERY_PROBE_INTERVAL', 5)

  @cached_class_property
  def adb_connect_recovery_probe_max_interval(self):
    return _env_non_negative_float('ADB_CONNECT_RECOVERY_PROBE_MAX_INTERVAL', 60)

  @cached_class_property
  def adb_disconnect_retry_cooldown(self):
    return _env_non_negative_float('ADB_DISCONNECT_RETRY_COOLDOWN', 45)

  @cached_class_property
  def device_health_ttl(self):
    return _env_non_negative_float('ADB_DEVICE_HEALTH_TTL', 3)

  @cached_class_property
  def connection_coordinator(self) -> '_AdbConnectionCoordinator':
    return _AdbConnectionCoordinator(
      self.adb_connect_concurrency,
      self.adb_connect_cooldown,
      self.adb_connect_failure_quarantine,
      self.adb_disconnect_retry_cooldown,
      self.adb_connect_recovery_probe_interval,
      self.adb_connect_recovery_probe_max_interval,
    )

  @cached_class_property
  def adb_path(self):
    return Configuration.adb


class _AdbConnectionCoordinator:

  def __init__(
      self, concurrency, cooldown, failure_quarantine, disconnect_cooldown=None,
      recovery_probe_interval=5, recovery_probe_max_interval=60):
    self.concurrency = concurrency
    self.semaphore = threading.BoundedSemaphore(concurrency)
    self.cooldown = cooldown
    self.disconnect_cooldown = cooldown if disconnect_cooldown is None else disconnect_cooldown
    self.failure_quarantine = failure_quarantine
    self.recovery_probe_interval = recovery_probe_interval
    self.recovery_probe_max_interval = max(
      recovery_probe_interval, recovery_probe_max_interval,
    )
    self._guard = threading.Lock()
    self._endpoint_locks = {}
    self._states = {}
    self._server_metrics = {}
    self._metrics = {
      'tcp_probe_attempts': 0,
      'tcp_probe_successes': 0,
      'tcp_probe_failures': 0,
      'recovery_probe_attempts': 0,
      'recovery_probe_successes': 0,
      'recovery_probe_failures': 0,
      'recovery_probe_skips': 0,
      'connect_attempts': 0,
      'connect_successes': 0,
      'connect_failures': 0,
      'connect_cooldown_skips': 0,
      'connect_cooldown_reuses': 0,
      'disconnect_attempts': 0,
      'disconnect_successes': 0,
      'disconnect_failures': 0,
    }

  @contextmanager
  def endpoint_lock(self, endpoint):
    with self._guard:
      entry = self._endpoint_locks.get(endpoint)
      if entry is None:
        entry = {'lock': threading.Lock(), 'users': 0}
        self._endpoint_locks[endpoint] = entry
      entry['users'] += 1
      lock = entry['lock']
    try:
      with lock:
        yield
    finally:
      with self._guard:
        entry['users'] -= 1
        if entry['users'] == 0 and self._endpoint_locks.get(endpoint) is entry:
          self._endpoint_locks.pop(endpoint, None)

  def in_cooldown(self, endpoint, now):
    with self._guard:
      state = self._states.get(endpoint)
      if not state:
        return False, 0
      remaining = state['retry_after'] - now
      return remaining > 0, max(remaining, 0)

  def in_connect_quarantine(self, endpoint, now):
    with self._guard:
      state = self._states.get(endpoint)
      if not state or state['failures'] <= 0:
        return False
      return state['retry_after'] > now

  def recovery_probe_due(self, endpoint, now):
    with self._guard:
      state = self._states.get(endpoint)
      if not state or state['failures'] <= 0 or state['retry_after'] <= now:
        return False, 0
      remaining = state.get('next_recovery_probe_after', now) - now
      return remaining <= 0, max(remaining, 0)

  # Backward-compatible internal name; connect quarantine is the only
  # quarantine represented by this predicate.
  def in_failure_quarantine(self, endpoint, now):
    return self.in_connect_quarantine(endpoint, now)

  def disconnect_cleanup_due(self, endpoint, now):
    """Return whether an owner should try to remove a stale transport."""
    with self._guard:
      state = self._states.get(endpoint)
      if state is None or state.get('last_disconnect_attempt') is None:
        return True
      if state.get('last_disconnect_ok'):
        return False
      return state.get('disconnect_retry_after', 0) <= now

  def recent_connection_is_usable(self, endpoint, now):
    with self._guard:
      state = self._states.get(endpoint)
      return bool(
        state and state.get('failures') == 0
        and state.get('transport_registered')
        and state.get('retry_after', 0) > now
      )

  def _recovery_probe_delay(self, attempts):
    exponent = min(max(int(attempts), 0), 30)
    return min(
      self.recovery_probe_interval * (2 ** exponent),
      self.recovery_probe_max_interval,
    )

  def record_metric(self, name, endpoint=None):
    with self._guard:
      self._metrics[name] = self._metrics.get(name, 0) + 1
      if endpoint is not None:
        port = adb_server_port_for(endpoint)
        metrics = self._server_metrics.setdefault(port, {})
        metrics[name] = metrics.get(name, 0) + 1

  def record_success(self, endpoint, now, error_code=AdbErrorCode.OK, elapsed_ms=None):
    with self._guard:
      self._states[endpoint] = {
        'last_attempt': now,
        'retry_after': now + self.cooldown,
        'failures': 0,
        'last_error': error_code,
        'last_elapsed_ms': elapsed_ms,
        'server_port': adb_server_port_for(endpoint),
        'transport_registered': True,
        'last_disconnect_attempt': None,
        'disconnect_retry_after': 0,
        'last_disconnect_ok': None,
        'recovery_probe_attempts': 0,
        'next_recovery_probe_after': 0,
        'last_recovery_probe_ok': None,
      }

  def record_failure(self, endpoint, now, error_code=AdbErrorCode.COMMAND_FAILED, elapsed_ms=None):
    with self._guard:
      state = self._states.get(endpoint)
      new_quarantine = bool(
        state is None or state.get('failures', 0) <= 0
        or state.get('retry_after', 0) <= now
      )
      if state is None:
        state = {}
        self._states[endpoint] = state
      if new_quarantine:
        state['recovery_probe_attempts'] = 0
        state['next_recovery_probe_after'] = (
            now + self._recovery_probe_delay(0)
        )
        state['last_recovery_probe_ok'] = None
      else:
        recovery_attempts = state.get('recovery_probe_attempts', 0)
        state['next_recovery_probe_after'] = max(
          state.get('next_recovery_probe_after', 0),
          now + self._recovery_probe_delay(recovery_attempts),
        )
      state['last_attempt'] = now
      state['retry_after'] = now + self.failure_quarantine
      state['failures'] = state.get('failures', 0) + 1
      state['last_error'] = error_code
      state['last_elapsed_ms'] = elapsed_ms
      state['server_port'] = adb_server_port_for(endpoint)
      state['transport_registered'] = False
      return state['failures']

  def record_recovery_probe(self, endpoint, now, succeeded, elapsed_ms=None):
    """Consume one recovery probe slot without clearing connect quarantine."""
    with self._guard:
      state = self._states.get(endpoint)
      if not state or state.get('failures', 0) <= 0:
        return 0, 0
      attempts = state.get('recovery_probe_attempts', 0) + 1
      delay = self._recovery_probe_delay(attempts)
      state['recovery_probe_attempts'] = attempts
      state['next_recovery_probe_after'] = now + delay
      state['last_recovery_probe_ok'] = bool(succeeded)
      state['last_recovery_probe_elapsed_ms'] = elapsed_ms
      return attempts, delay

  def record_transport_disconnect(self, endpoint, now, succeeded):
    with self._guard:
      state = self._states.setdefault(endpoint, {
        'last_attempt': now,
        'retry_after': now,
        'failures': 0,
        'last_error': AdbErrorCode.OK,
        'last_elapsed_ms': None,
        'server_port': adb_server_port_for(endpoint),
        'transport_registered': False,
      })
      state['last_disconnect_attempt'] = now
      state['last_disconnect_ok'] = bool(succeeded)
      state['disconnect_retry_after'] = 0 if succeeded else now + self.disconnect_cooldown
      state['server_port'] = adb_server_port_for(endpoint)
      if succeeded:
        state['transport_registered'] = False

  def has_registered_transport(self, endpoint):
    with self._guard:
      state = self._states.get(endpoint)
      return bool(state and state.get('transport_registered'))

  def mark_transport_disconnected(self, endpoint):
    with self._guard:
      state = self._states.get(endpoint)
      if state is not None:
        state['transport_registered'] = False

  def forget(self, endpoint):
    with self._guard:
      self._states.pop(endpoint, None)

  def snapshot(self, now=None):
    if now is None:
      now = time.monotonic()
    with self._guard:
      endpoints = {
        endpoint: {
          'failures': state['failures'],
          'retry_after': state['retry_after'],
          'quarantined': state['retry_after'] > now and state['failures'] > 0,
          'cooldown_remaining': max(0, state['retry_after'] - now),
          'last_error': state.get('last_error'),
          'last_elapsed_ms': state.get('last_elapsed_ms'),
          'server_port': state.get('server_port', adb_server_port_for(endpoint)),
          'transport_registered': bool(state.get('transport_registered')),
          'last_disconnect_ok': state.get('last_disconnect_ok'),
          'recovery_probe_attempts': state.get('recovery_probe_attempts', 0),
          'recovery_probe_remaining': max(
            0, state.get('next_recovery_probe_after', 0) - now,
          ),
          'last_recovery_probe_ok': state.get('last_recovery_probe_ok'),
          'disconnect_retry_remaining': max(
            0, state.get('disconnect_retry_after', 0) - now,
          ),
        }
        for endpoint, state in self._states.items()
      }
      servers = {}
      for port in AdbConfig.adb_server_ports:
        server_endpoints = [state for state in endpoints.values() if state['server_port'] == port]
        servers[port] = {
          'metrics': dict(self._server_metrics.get(port, {})),
          'endpoint_count': len(server_endpoints),
          'transport_count': sum(
            1 for state in server_endpoints if state['transport_registered']
          ),
          'quarantined_count': sum(1 for state in server_endpoints if state['quarantined']),
        }
      return {
        'metrics': dict(self._metrics),
        'endpoints': endpoints,
        'servers': servers,
        'concurrency_limit': self.concurrency,
      }


def get_adb_connection_health():
  """Return process-local connection metrics and endpoint retry state."""
  return AdbConfig.connection_coordinator.snapshot()


def _adb_disconnect(device_name, timeout=None):
  kwargs = {'timeout': timeout} if timeout is not None else {}
  coordinator = AdbConfig.connection_coordinator
  with coordinator.semaphore:
    coordinator.record_metric('disconnect_attempts', device_name)
    result = run_adb_result("disconnect", device_name, **kwargs)
  coordinator.record_metric(
    'disconnect_successes' if result.ok else 'disconnect_failures', device_name,
  )
  coordinator.record_transport_disconnect(device_name, time.monotonic(), result.ok)
  return result.return_code, result.output


def _connect_response_matches(endpoint, ret_code, response):
  """Accept only the explicit success line emitted by ``adb connect``."""
  if ret_code != 0:
    return False
  if isinstance(response, bytes):
    response = response.decode('utf-8', errors='replace')
  else:
    response = str(response or '')
  success = re.compile(
    r'^(?:connected to|already connected to)\s+' + re.escape(endpoint) + r'$',
    re.IGNORECASE,
  )
  return any(success.fullmatch(line.strip()) for line in response.splitlines())


def _verify_transport(endpoint):
  token = 'albatross_adb_ready'
  result = run_adb_result('shell', f'echo {token}', device_id=endpoint, timeout=default_connect_timeout)
  if not result.ok:
    return result
  return AdbCommandResult(
    result.return_code,
    result.output,
    AdbErrorCode.OK if token in result.output.decode('utf-8', errors='replace').split()
    else AdbErrorCode.COMMAND_FAILED,
    result.elapsed_ms,
  )


def _clear_transport(device_name):
  if not device_name:
    return
  manager = _device_manager
  if manager is not None:
    with manager.endpoint_lock(device_name):
      device = manager.pop_cached_device(device_name)
      if parse_tcp_endpoint(device_name) is not None and not AdbConfig.adb_transport_owner:
        logger.info(f'adb disconnect {device_name} skipped in non-owner process')
        if device is not None:
          try:
            device.prevent_new_forwards()
            ports = device.close_rpc_clients()
            device.cleanup_forwards(ports, timeout=2)
          except Exception:
            logger.exception('failed to clean local resources for %s', device_name)
        return None
      return _clear_cached_transport(device_name, device)
  if parse_tcp_endpoint(device_name) is not None and not AdbConfig.adb_transport_owner:
    logger.info(f'adb disconnect {device_name} skipped in non-owner process')
    return None
  return _clear_cached_transport(device_name, None)


def _clear_cached_transport(device_name, device):
  ports = set()
  if device is not None:
    try:
      device.prevent_new_forwards()
      # Close local sockets and suppress their callbacks before adb-server
      # tears down the transport. This step deliberately issues no adb command.
      ports = device.close_rpc_clients()
    except Exception:
      ports = set(getattr(device, '_owned_forward_ports', set()))
  # A failed TCP transport must leave adb-server before any best-effort forward
  # cleanup can issue another device-scoped adb command.
  disconnect_ok = False
  try:
    disconnect_result = _adb_disconnect(device_name, timeout=default_connect_timeout)
    ret_code = disconnect_result[0] if isinstance(disconnect_result, tuple) else 0
    disconnect_ok = ret_code == 0
  except Exception:
    logger.info(f'adb disconnect {device_name} cleanup failed')
  if device is None:
    return disconnect_ok
  try:
    device.cleanup_forwards(ports, timeout=2)
  except Exception:
    logger.info(f'known forward cleanup for {device_name} failed')
  return disconnect_ok


def _record_disconnect_outcome(endpoint, disconnected):
  if disconnected:
    AdbConfig.connection_coordinator.forget(endpoint)
  else:
    AdbConfig.connection_coordinator.record_failure(
      endpoint, time.monotonic(), AdbErrorCode.DISCONNECT_FAILED,
    )


def try_connect(device_name, try_time=2):
  # Kept for API compatibility.  A connection attempt is deliberately one-shot
  # to avoid multiplying adb transport churn in callers that pass try_time > 1.
  del try_time
  endpoint = str(device_name).strip()
  adb_connect_enabled = AdbConfig.adb_connect_enabled
  if not endpoint or not adb_connect_enabled:
    if endpoint and not adb_connect_enabled:
      logger.info(f'adb connect {endpoint} disabled in this process')
    return False
  coordinator = AdbConfig.connection_coordinator
  with coordinator.endpoint_lock(endpoint):
    now = time.monotonic()
    cooling_down, remaining = coordinator.in_cooldown(endpoint, now)
    if cooling_down:
      if coordinator.recent_connection_is_usable(endpoint, now):
        coordinator.record_metric('connect_cooldown_reuses', endpoint)
        logger.info(f'adb connect {endpoint} reused recent connection ({remaining:.1f}s remaining)')
        return True

      if not coordinator.in_connect_quarantine(endpoint, now):
        coordinator.record_metric('connect_cooldown_skips', endpoint)
        logger.info(f'adb connect {endpoint} skipped during cooldown ({remaining:.1f}s remaining)')
        return False

      recovery_due, probe_remaining = coordinator.recovery_probe_due(endpoint, now)
      if (not AdbConfig.adb_tcp_probe_enabled
          or parse_tcp_endpoint(endpoint) is None
          or not recovery_due):
        coordinator.record_metric('connect_cooldown_skips', endpoint)
        coordinator.record_metric('recovery_probe_skips', endpoint)
        logger.info(
          f'adb connect {endpoint} remains quarantined '
          f'({remaining:.1f}s quarantine, {probe_remaining:.1f}s recovery probe)'
        )
        return False
      recovery_probe = True
    else:
      recovery_probe = False

    if AdbConfig.adb_tcp_probe_enabled:
      probe_started = time.monotonic()
      tcp_open = probe_tcp_endpoint(endpoint, AdbConfig.adb_tcp_probe_timeout)
      probe_elapsed_ms = (time.monotonic() - probe_started) * 1000
      if tcp_open is not None:
        coordinator.record_metric('tcp_probe_attempts', endpoint)
        coordinator.record_metric(
          'tcp_probe_successes' if tcp_open else 'tcp_probe_failures', endpoint,
        )
      if recovery_probe:
        coordinator.record_metric('recovery_probe_attempts', endpoint)
        coordinator.record_metric(
          'recovery_probe_successes' if tcp_open else 'recovery_probe_failures', endpoint,
        )
        attempts, delay = coordinator.record_recovery_probe(
          endpoint, time.monotonic(), tcp_open is True, probe_elapsed_ms,
        )
        if tcp_open is not True:
          logger.info(
            f'adb connect {endpoint} remains quarantined: recovery TCP probe failed '
            f'(attempt {attempts}, next probe in {delay:.1f}s)'
          )
          return False
      if tcp_open is False:
        failures = coordinator.record_failure(
          endpoint, time.monotonic(), AdbErrorCode.TCP_UNREACHABLE, probe_elapsed_ms,
        )
        logger.debug(
          f'adb connect {endpoint} skipped: TCP probe failed '
          f'({failures} consecutive failures); '
          f'quarantined for {coordinator.failure_quarantine:.0f}s'
        )
        if AdbConfig.adb_transport_owner:
          _clear_transport(endpoint)
        return False

    with coordinator.semaphore:
      coordinator.record_metric('connect_attempts', endpoint)
      connect_result = run_adb_result("connect", endpoint, timeout=default_connect_timeout)
      connected = _connect_response_matches(
        endpoint, connect_result.return_code, connect_result.output,
      )
      verification = _verify_transport(endpoint) if connected else None
      verified = connected and verification.ok

    now = time.monotonic()
    if connected and verified:
      coordinator.record_success(
        endpoint, now, elapsed_ms=connect_result.elapsed_ms + verification.elapsed_ms,
      )
      coordinator.record_metric('connect_successes', endpoint)
      return True

    error_code = (
      (connect_result.error_code if connect_result.error_code != AdbErrorCode.OK
       else AdbErrorCode.COMMAND_FAILED)
      if not connected else verification.error_code
    )
    elapsed_ms = connect_result.elapsed_ms + (verification.elapsed_ms if verification else 0)
    failures = coordinator.record_failure(endpoint, now, error_code, elapsed_ms)
    coordinator.record_metric('connect_failures', endpoint)
    reason = 'connect response' if not connected else 'transport verification'
    logger.info(
      f'adb connect {endpoint} failed during {reason} error={error_code} '
      f'({failures} consecutive failures); '
      f'quarantined for {coordinator.failure_quarantine:.0f}s'
    )
    _clear_transport(endpoint)
    return False


def disconnect(device_name):
  endpoint = str(device_name).strip()
  if not endpoint:
    return
  device = _device_manager.get_cached_device(endpoint) if _device_manager is not None else None
  if device is not None:
    logger.info(f'disconnect cached device and clean known forwards: {endpoint}')
  disconnected = _clear_transport(endpoint)
  if disconnected is not None:
    _record_disconnect_outcome(endpoint, disconnected)
  return bool(disconnected)


default_try_time = 3
default_timeout = 2


def probe_device_alive(device_name, try_time=None):
  if not try_time:
    try_time = default_try_time
  if parse_tcp_endpoint(device_name) is not None:
    timeout = min(default_timeout * 2, 10)
  else:
    timeout = default_timeout
  last_result = None
  for i in range(try_time):
    last_result = run_adb_result("shell", "echo ping", device_id=device_name, timeout=timeout)
    if last_result.ok and last_result.output.startswith(b'ping'):
      return True, last_result
    if i < try_time - 1:
      time.sleep(0.5)
  return False, last_result


def check_device_alive(device_name, try_time=None):
  return probe_device_alive(device_name, try_time)[0]


def invalidate_device_health(device_name, reason='device_event'):
  manager = _device_manager
  if manager is not None:
    manager.invalidate_health(device_name, reason)


def file_md5(file_path):
  md5 = hashlib.md5()
  try:
    with open(file_path, 'rb') as f:
      while chunk := f.read(8192):
        md5.update(chunk)
    return md5.hexdigest()
  except IOError as e:
    return None


pkg_pattern = re.compile(r"package:([\w.]+)(?:\s+|$)")

md5_pattern = re.compile(r"[0-9a-f]{32}")

resume_activity_pattern = re.compile(r"mResumedActivity: ActivityRecord{\w+\s\w+\s([\w\.]+/[\w\.$]+)")

# attach 系列失败时的诊断信息。背景:早先全失败与"app 没在运行"一样只返回 [](空列表),
# "进程不在 / 注入被拒 / dex 推不上去 / 插件加载失败"四种情况无法区分,只能手工分步调用定位。
# 即设备上 attach 已完成后 server 侧再补的一次 silent 空请求，用于触发 RPC 通道自检。
_inject_result_hints = {
  InjectResult.INJECT_PROCESS_SLEEPING: '目标进程处于 sleeping/frozen 状态,先 stop_app + start_app 再注入',
  InjectResult.PROCESS_DEAD: '进程已退出,重新取 pid(get_java_processes_by_uid)并确认目标还活着',
  InjectResult.ARCH_NO_SUPPORT: '进程架构不受支持,检查设备 ABI/32-64 位与部署库是否配套',
  InjectResult.NO_LIB: '注入库缺失,resource 目录可能没刷新(先跑 script/update_resource.py)',
  InjectResult.FAIL: '注入失败,多为目标进程起得不干净——stop_app + start_app 后重试',
  InjectResult.CREATE_FAIL: '注入创建失败(空间/权限?),看设备端日志后用 stop_app + start_app 重试',
}

_plugin_result_hints = {
  DexLoadResult.DEX_SEND_ERR: '插件 dex 没送到设备,确认推送结果与设备侧路径',
  DexLoadResult.DEX_NOT_EXIT: '设备侧插件 dex 不存在,先 register_plugin / push_file(也可能是 agent dex 没推上去)',
  DexLoadResult.DEX_NO_JVM: '目标进程不是 Java 进程(或 JVM 未就绪)',
  DexLoadResult.DEX_VM_ERR: '目标进程 VM 异常,检查 ABI 与进程状态',
  DexLoadResult.DEX_LOAD_FAIL: 'dex 加载失败(损坏/不配套),确认推的是最新构建',
  DexLoadResult.DEX_CLASS_NO_FIND: 'dex 里没有这个插件类,检查 plugin_class 全名',
  DexLoadResult.DEX_INIT_FAIL: '插件初始化失败,看插件日志与设备端 albatross 日志',
  DexLoadResult.METHOD_NO_FIND: '插件入口方法没找到,检查 register_func 与生命周期方法名',
  DexLoadResult.DEX_SYSTEM_SERVER_ERR: 'system_server 侧报错,看 system_server 日志',
  DexLoadResult.DEX_PROCESS_SLEEPING: '插件加载时进程处于 sleeping 状态,stop_app + start_app 后重试',
  DexLoadResult.DEX_HALF_INIT:
    '目标进程里 agent 端点活着但 Java RPC 表没注册(首次 load_dex 的 Java 初始化失败,'
    '之后每次 load_dex 都被 refuse-re-init)=半初始化:只能重启目标进程,并先修好首次失败'
    '的原因(agent dex 与 native 库配套/命名空间一致);看设备端 Albatross 日志里 '
    'SystemServerInjectAgent.loadLibrary 打的是哪一条(核心 init 失败/createServer null/init 返回 false)',
  DexLoadResult.DEX_NEED_RESTART:
    '零 ClassLoader 装载下插件类 define 进的是既有 app loader,同一 loader 内同名类不可重定义 '
    '=> 插件代码变了只能重启进程;去掉 reload 直接 --restart 重启后重新注入',
}

_result_hints = {
  'inject_albatross': _inject_result_hints,
  'load_plugin': _plugin_result_hints,
  'load_plugin_by_id': _plugin_result_hints,
}

# app 侧 Java API 的探针：AppApi.getPackageName 的 RPC 名。它只在 agent **Java**
# 初始化（Albatross.initRpcClass + createServer）之后才注册；只注入 native 的进程
# RPC 表里只有基础方法（实测 37 个），没有它。
#
# 为什么"注入成功"必须落到这张表上：`load_plugin` 返回 20/21 都不代表 Java 侧真的
# 起来了——旧库把首次失败（DEX_CLASS_NO_FIND / DEX_INIT_FAIL）留在路径备忘里，第二次
# 调用直接回 21（DEX_ALREADY_LOAD）：端点活着、业务 API 全缺，客户端直到调用
# `current_activity()` 才炸 `AttributeError: ... has no rpc api or broadcast`
# （Wifi1 2026-11-18 现场）。原生侧已由 14ab42b3 修掉"21 假成功"，客户端这一层是
# 老库/老 server 仍在线上时的兜底判定（与 system_server agent 半初始化同源的问题）。
APP_AGENT_PROBE_API = 'get_package_name'


def result_name(result):
  """返回码 → '名字(值)';裸 int/未知值也能渲染。"""
  if result is None:
    return None
  name = getattr(result, 'name', None)
  try:
    value = int(result)
  except (TypeError, ValueError):
    return str(result)
  return f'{name}({value})' if name else str(value)


def attach_failure(stage, result=None, pid=None, detail=None, hint=None):
  """一条失败记录;日志汇总与实际抛出的 AttachFailed.failures 用同一份结构。"""
  return {'pid': pid, 'stage': stage, 'result': result_name(result), 'detail': detail,
    'hint': hint or _result_hints.get(stage, {}).get(result)}


def no_process_failure(target, uid):
  if not uid:
    return attach_failure('process', detail=f'{target}: 包未安装或 uid 解析失败',
      hint='确认包名正确、设备上确实装了该 app(get_package_uid)')
  return attach_failure('process', detail=f'{target}: uid={uid} 没有运行中的 java 进程',
    hint='先 stop_app + start_app 把 app 拉起来再 attach')


def format_attach_failures(failures):
  lines = []
  for item in failures:
    line = f"pid={item['pid']} {item['stage']}"
    if item.get('result'):
      line += f" -> {item['result']}"
    if item.get('detail'):
      line += f" ({item['detail']})"
    if item.get('hint'):
      line += f"; {item['hint']}"
    lines.append(line)
  return lines


def report_attach_failures(action, target, failures, succeeded=0, raise_on_fail=False):
  """失败汇总进日志(全失败 error / 部分失败 warning);全失败且要求时抛 AttachFailed。"""
  if not failures:
    return
  if succeeded:
    log = logger.warning
    log(f'{action} {target}: 部分失败(成功 {succeeded} 项),以下失败:')
  else:
    log = logger.error
    log(f'{action} {target}: 全部失败:')
  for line in format_attach_failures(failures):
    log('  - %s', line)
  if not succeeded and raise_on_fail:
    raise AttachFailed(action, target, failures)


_ANON_DEX_SOURCE_MARKER = 'extracted in memory from '


def mapped_agent_source(path):
  """maps 里的一条路径 → 它对应的 agent dex **来源文件**；不是 agent dex 返回 None。

  ART 有两种加载形态，判断"agent 是否已加载"必须都认：
  - 文件映射（裸 dex / stored zip）：``/data/local/tmp/albatross_server.dex``
  - 内存 dex（``FLAG_ANTI_DETECTION`` 的 InMemoryDexClassLoader，或 zip 里 deflate 的
    classes*.dex 被 ExtractToMemMap）：
    ``[anon:dalvik-classes.dex extracted in memory from /data/local/tmp/albatross_server.dex]``
    ``[anon:dalvik-classes3.dex extracted in memory from /data/.../x.dex!classes3.dex]``

  只认 ``.dex``/``.jar`` 结尾的文件映射会漏掉第二种，症状是"agent 明明注入成功、客户端
  却认为没注入"——版本门控因此永不触发，旧 agent 静默不更新（形态见
  
  """
  source = path
  marker_at = source.find(_ANON_DEX_SOURCE_MARKER)
  if marker_at >= 0:
    source = source[marker_at + len(_ANON_DEX_SOURCE_MARKER):]
    if source.endswith(']'):
      source = source[:-1]
    entry_at = source.find('!')
    if entry_at >= 0:
      source = source[:entry_at]
    if source.endswith(' (deleted)'):
      source = source[:-len(' (deleted)')]
  elif not source.startswith('/'):
    # [anon:dalvik-jit-code-cache] / [anon:dalvik-DEX data] / memfd:... 等：不是 agent dex
    return None
  source = source.strip()
  return source or None


def _apk_file_list(apk):
  """install 系列入参展开成 apk 文件列表（保留"一组"语义）。

  split apk（App Bundle 拆包）一个包对应多个 apk：``base.apk`` + ``split_config.*.apk``，
  pm 必须一次装齐，所以列表不逐个安装。接受：
  - 单个 apk 路径（str / os.PathLike）
  - 含 ``*.apk`` 的目录（``dump_apk`` 拉多 apk 包得到的就是这种目录）
  - 上述两者的序列
  """

  def expand(item):
    path = os.fsdecode(os.fspath(item))
    if os.path.isdir(path):
      names = sorted((name for name in os.listdir(path)
        if name.lower().endswith('.apk') and os.path.isfile(os.path.join(path, name))),
        key=lambda name: (not name.startswith('base'), name))
      if not names:
        raise ValueError(f'no apk file in directory {path}')
      return [os.path.join(path, name) for name in names]
    return [path]

  if isinstance(apk, (str, bytes, os.PathLike)):
    files = expand(apk)
  else:
    files = []
    for item in apk:
      files.extend(expand(item))
  if not files:
    raise ValueError('no apk file to install')
  return files


# APK 内 ABI 目录名 -> 安装后 /data/app/<pkg>/lib/ 下的目录名（Android 用短名）。
_APK_ABI_TO_LIB_DIR = {
  'arm64-v8a': 'arm64',
  'armeabi-v7a': 'arm',
  'x86': 'x86',
  'x86_64': 'x86_64',
}


def _shell_dq(text):
  """双引号 shell 引用；**不引入单引号**。

  `shell(su_cmd=True)` 只在命令不含 `'` 时用 ``su -c '<cmd>'``（单引号保护内层的
  `$p`/`$(...)`）；一旦命令里有 `'` 就退化成 ``su -c "<cmd>"``，变量会被外层 shell
  提前展开。`shlex.quote()` 对含 `~` 的 `/data/app/~~xxx/...` 会加单引号，正好踩中这个
  坑（实测把 7 个 lib 全判成 missing），所以路径用这里的手工双引号引用。
  """
  return '"' + str(text).replace('\\', '\\\\').replace('"', '\\"') \
      .replace('$', '\\$').replace('`', '\\`') + '"'


# 传输/安装超时估算。超时是"链路卡死/设备无响应"的兜底，不是性能断言：机队里的
# split 包动辄 1~2GB，正常推送就要几分钟到几十分钟，固定 120s 会把**正常传输**判成
# 超时（push 被 kill，落点还可能留下截断文件）。所以 push/install 的默认超时按体积
# 折算：固定预算 + 体积 / 保守吞吐。吞吐取远低于实测的值（USB 2.0 实测 8~30 MiB/s、
# 无线 adb 1~5 MiB/s）——宁可等久，也不要误杀正常的大包传输。
_INSTALL_TIMEOUT_FIXED = 120
_PUSH_RATE_USB_MIB_S = 2.0
_PUSH_RATE_TCP_MIB_S = 1.0
_MIB = 1024 * 1024
# 设备侧 md5sum 不按体积估：toybox 的 md5 是 CPU 绑定（实测 RMX3357：256MiB 真实
# 文件 1.1~1.3s、2GiB 稀疏文件 9~10s ≈ 200 MB/s；x86_64 模拟器 2GiB 4.3s ≈ 470 MB/s），
# 2GB 也就 5~10s，固定给 120s 已有 10x 以上余量。原来的 shell 默认 20s 对大文件只剩
# 2~4x 余量，慢盘/高负载下会被 kill 成 None，让 push/pull 的完整性校验静默跳过。
_MD5_TIMEOUT = 120


def _transfer_timeout(size_bytes, rate_mib_s, fixed=_INSTALL_TIMEOUT_FIXED):
  """按体积估超时（秒）：固定预算 + 体积 / 保守吞吐，向上取整。

  大小未知（None/0/stat 失败）时只给固定预算。返回的总是正数，可以直接传给
  ``shell``/``adb_cmd``——注意 ``shell(cmd, timeout=None)`` 实际会落到 ``run_shell``
  的默认 20s，大文件必须显式给值。
  """
  try:
    size = max(int(size_bytes or 0), 0)
  except (TypeError, ValueError):
    size = 0
  return fixed + int(math.ceil(size / float(rate_mib_s * _MIB)))


def _apk_native_lib_sizes(apk_files, apk_abi):
  """APK 里 ``lib/<apk_abi>/*.so`` 的 {文件名: 未压缩大小}（apk_abi 是 arm64-v8a 这类长名）。

  安装期损坏（设备重启/存储抖动打断 pm 的 lib 解包）会让包"装成功"但提取出来的
  native lib 变成全零（实测出现过整个 so 几十/几十万字节全零、加载时
  ``bad ELF magic: 00000000``）。校验需要两个基准：文件名
  （期望被解出来的集合）和 APK 条目的未压缩大小（检测截断/半写）。
  split 包里 lib 按 ABI 分在不同 apk，跨全部文件取并集（同名取较大者）。
  """
  sizes = {}
  for apk in apk_files:
    try:
      with zipfile.ZipFile(apk) as zf:
        for info in zf.infolist():
          parts = info.filename.split('/')
          if (len(parts) == 3 and parts[0] == 'lib' and parts[1] == apk_abi
              and parts[2].endswith('.so')):
            name = parts[2]
            if info.file_size > sizes.get(name, -1):
              sizes[name] = info.file_size
    except Exception as exc:
      logger.debug('cannot read native libs from %s: %s', apk, exc)
  return sizes


# extractNativeLibs=false 的包由 zipalign -p 4 打包：lib/<abi>/*.so 在 zip 里
# **未压缩**（ZIP_STORED）且**数据**偏移 4K 对齐，Android 直接 mmap APK 里的 .so。
# 注意对齐的是数据偏移（local header + 30 + 文件名 + extra），不是 header_offset：
# 实测真实直载 APK（OpenID/EasyEUICC 等）数据偏移 % 4096 == 0，而 header_offset
# % 4096 全部非零（local header 本身不参与页对齐）。
_ZIP_STORED_ALIGNMENT = 4096
_ZIP_LOCAL_HEADER_SIZE = 30


def _zip_entry_data_offset(apk, info):
  """zip 条目**数据**起始偏移 = local header 偏移 + 30 + 文件名长 + extra 长。

  读不出来的条目（截断/签名不符）返回 None，调用方按"非直载"处理。
  """
  try:
    with open(apk, 'rb') as fp:
      fp.seek(info.header_offset)
      header = fp.read(_ZIP_LOCAL_HEADER_SIZE)
  except (OSError, ValueError):
    return None
  if len(header) != _ZIP_LOCAL_HEADER_SIZE or header[:4] != b'PK\x03\x04':
    return None
  name_len = int.from_bytes(header[26:28], 'little')
  extra_len = int.from_bytes(header[28:30], 'little')
  return info.header_offset + _ZIP_LOCAL_HEADER_SIZE + name_len + extra_len


def _apk_native_libs_loaded_directly(apk_files, apk_abi):
  """APK 的 native lib 是否按 ``extractNativeLibs=false`` 直载形态打包。

  判据（与 Android 的直载要求一致）：``lib/<apk_abi>/*.so`` 全部
  ``compress_type == ZIP_STORED`` 且数据偏移 4K 对齐。这种包安装后设备上
  ``<codedir>/lib/<abi>/`` 可能不存在或为空（lib 直接从 APK mmap），
  不能用"解包目录里的条目"来校验，看到空报告是正常形态、不是损坏。

  split 包要检查全部文件：只有**所有** lib 条目都满足直载形态才返回 True；
  任一条目被压缩/未对齐（或 APK 读不出来）都返回 False，保持原有的解包校验。
  没有任何 lib 条目（如纯配置 split）不影响结论，但全部文件都没有时返回 False。
  """
  lib_entries = 0
  for apk in apk_files:
    try:
      with zipfile.ZipFile(apk) as zf:
        for info in zf.infolist():
          parts = info.filename.split('/')
          if (len(parts) != 3 or parts[0] != 'lib' or parts[1] != apk_abi
              or not parts[2].endswith('.so')):
            continue
          lib_entries += 1
          if info.compress_type != zipfile.ZIP_STORED:
            return False
          data_offset = _zip_entry_data_offset(apk, info)
          if data_offset is None or data_offset % _ZIP_STORED_ALIGNMENT:
            return False
    except Exception as exc:
      logger.debug('cannot read native libs from %s: %s', apk, exc)
      return False
  return lib_entries > 0


def _parse_installed_lib_report(text):
  """``name|size|前4字节hex`` 行 -> {name: (size, magic)}；畸形行忽略。"""
  report = {}
  for line in (text or '').splitlines():
    parts = line.strip().split('|')
    if len(parts) != 3 or not parts[0]:
      continue
    try:
      report[parts[0]] = (int(parts[1]), parts[2].lower())
    except ValueError:
      continue
  return report


def _corrupt_native_libs(expected_sizes, report):
  """期望的 native lib 与设备上实际解出来的对照，返回 [(name, 原因)]。

  判据只认"安装期损坏"的确定形态（避免把非 ELF 的合法载荷误杀）：
  - 期望的文件没被解出来（missing）；
  - 0 字节（empty）；
  - 前 4 字节全零（``00000000`` / 空）= 现场 ``bad ELF magic: 00000000`` 的形态；
  - 大小与 APK 条目不符（truncated）。
  """
  bad = []
  for name, want in expected_sizes.items():
    got = report.get(name)
    if got is None:
      bad.append((name, 'missing'))
      continue
    size, magic = got
    if size == 0:
      bad.append((name, 'empty'))
    elif magic in ('', '00000000', '0000000000000000'):
      bad.append((name, 'zeroed'))
    elif size != want:
      bad.append((name, f'truncated {size}!={want}'))
  return bad


class PushStatus:
  """push_file_ex 的三态：UNCHANGED=设备上本来就是这个内容，UPDATED=本次改了设备文件，
  FAILED=没推成功（源文件缺失/降级守卫拒绝/目录不可写且无 root/校验失败）。

  设备暂时不可达（adb 通道错误/超时）不落在 FAILED：push_file_ex 抛 DeviceOffline，
  由调用方按离线重连后重试——它不代表设备上的内容或权限有任何问题。

  旧接口 push_file() 只回 UPDATED（历史语义），需要区分"没变"和"没推上去"的调用方用
  push_file_ex——system_server agent 的重启判定必须区分：推送失败时设备上可能是任意旧
  版本，拿本地版本去比会每次调用都重启一次。"""
  UNCHANGED = 'unchanged'
  UPDATED = 'updated'
  FAILED = 'failed'


class AlbatrossDevice(object):
  anti_detection = True
  auto_subscribe_system_server = True

  ret_code: int
  shell_user = 'shell'
  lib_dst: str
  lib_dir: str
  lib32_dir: str
  update_kill = True
  # 默认开启：只有 agent 版本真的变新（running < deployed）才重启 system_server。
  # NOT_UPDATE_SYSTEM_SERVER=1（true/yes/on）关闭这个能力——只推文件、不重启，
  # 运行中的 agent 保持旧版本。
  update_kill_system_server = not _env_bool('NOT_UPDATE_SYSTEM_SERVER', False)
  lib32_dst: str
  max_launch_count = 20
  reconnect = True
  cached_ip = False
  usb_mode = True
  load_kpm_impl = None
  support_kpm = False

  @cached_class_property
  def adb(self):
    return Configuration.adb

  def __init__(self, device_id):
    self.device_id = device_id
    self._owned_forward_ports = set()
    self._forward_lock = threading.RLock()
    self._forward_closed = False
    # (system_server pid, 实测命名空间)：system_server 重启换 agent 后 pid 变化，
    # 缓存自动失效（同 pid 换 agent 不可能，load_dex 拒绝 re-init）。
    self._system_server_namespace_cache = None
    self._set_adb_transport(device_id)
    self.process_launch_callback = {}
    self.app_launch_count = {}
    endpoint = parse_tcp_endpoint(device_id)
    self.usb_mode = endpoint is None
    if endpoint is not None:
      self.usb_mode = False
      self.connect_ip, self.tcp_port = endpoint
    else:
      if AlbatrossDevice.cached_ip:
        self.connect_ip = self.get_device_ip()
        port = self.getprop('service.adb.tcp.port')
        if port:
          self.tcp_port = int(port)

  def _set_adb_transport(self, device_id, server_port=None):
    if server_port is None:
      server_port = adb_server_port_for(device_id)
    self.adb_device_id = device_id
    self.adb_server_port = server_port
    prefix = [AdbConfig.adb_path, '-P', str(server_port), '-s', device_id]
    self.cmd = ' '.join(prefix) + ' '
    self.shellcmd_list = prefix + ['shell']
    self.shellcmd = ' '.join(self.shellcmd_list) + ' '

  @cached_property
  def mount_paths(self):
    return {}

  def shell(self, cmd, timeout=None, su_cmd=False, return_code=False) -> list | str | tuple:
    start_time = time.time()
    for i in range(4):
      shell_prefix = self.shellcmd_list
      if su_cmd:
        if "'" not in cmd:
          command = shell_prefix + [f"{self.su_file} -c '{cmd}'"]
        else:
          # Android 远端始终是 POSIX sh（与宿主是否 win32 无关，且下方 run_shell 走 shell=False）：
          # 用 POSIX 单引号转义副本，绝不原地修改 cmd（重试循环会二次转义），
          # 且避免外层非 root shell 对双引号内的 $var / $(...) 提前展开。
          escaped = cmd.replace("'", "'\\''")
          command = shell_prefix + [f"{self.su_file} -c '{escaped}'"]
      else:
        command = shell_prefix + [cmd]
      if timeout:
        ret = run_shell(command, timeout=timeout, shell=False)
      else:
        ret = run_shell(command, shell=False)
      ret_code = ret[0]
      result = ret[1].decode().strip()
      if 'not found' in result:
        transport_id = getattr(self, 'adb_device_id', self.device_id)
        if f"device '{transport_id}' not found" in result:
          if i < 1:
            continue
          if i < 2:
            time.sleep(0.2)
            continue
          invalidate_device_health(self.device_id, 'device_not_found')
          raise DeviceOffline(self)
      elif 'error: device offline' in result:
        invalidate_device_health(self.device_id, 'device_offline')
        raise DeviceOffline(self)
      end_time = time.time()
      cost = end_time - start_time
      if cost > 10:
        logger.info(f'device {self.device_id} run {cmd[:32]} cost {cost}s')
      if return_code:
        return ret_code, result
      self.ret_code = ret_code
      return result

    raise DeviceOffline(self)

  @cached_property
  def serial_no(self):
    return self.get_serial()

  def get_serial(self):
    device_id = self.device_id
    if parse_tcp_endpoint(device_id) is None:
      return device_id
    return self.getprop('ro.serialno')

  def device_alive(self, try_time=2):
    if self.usb_mode:
      return check_device_alive(self.device_id, try_time)
    return check_device_alive(self.get_connect_device_id(), try_time)

  # ime_server=pkg/class
  def set_ime(self, ime_service, enable=True):
    if enable:
      self.root_shell(f"ime enable {ime_service} && ime set {ime_service}")
    else:
      self.root_shell("ime disable " + ime_service)

  @property
  def is_screen_on(self):
    for i in range(3):
      ret_str = self.run_as_shell("dumpsys power | grep -E 'mWakefulness=|Display Power'")
      if 'Error' in ret_str:
        if "Can't find service" in ret_str:
          return None
        return True
      if 'mWakefulness=' in ret_str:
        return 'mWakefulness=Awake' in ret_str
      match = re.search(r"Display Power: state=(\w+)", ret_str)
      if not match:
        continue
      return match.group(1) == 'ON'
    self.reboot('power service dead')
    raise DeviceReboot(f'device {self.device_id} power dead')

  def wake_up(self):
    ret = self.is_screen_on
    if not ret:
      if ret is None:
        self.reboot('power service dead')
        return
      self.run_as_shell("input keyevent 26")
    else:
      self.click(1, 1)

  def lock_screen(self):
    if self.is_screen_on:
      self.run_as_shell("input keyevent 26")

  def click(self, x, y):
    if x and y:
      self.run_as_shell(f"input tap {x} {y}")
      return True
    return False

  def back(self):
    self.shell('input keyevent 4')

  reboot_callback = None

  def reboot(self, reason=None, wait_time=0):
    try:
      time_id = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time()))
      if reason:
        logger.info(f'reboot device {self.device_id} by {reason}, wait {wait_time}')
        self.shell(f"echo '{time_id} {reason} {wait_time}' >> /data/local/tmp/reboot_{self.serial_no}")
      else:
        self.shell(f"echo '{time_id} {wait_time}' >> /data/local/tmp/reboot_{self.serial_no}")
    except:
      pass
    if self.reboot_callback:
      try:
        self.reboot_callback(self, reason)
      except:
        pass
    # 重启后 server 进程必然没了：插件环境缓存不能再当真
    self._invalidate_plugin_env('device reboot')
    self.adb_cmd('reboot')
    if wait_time > 0:
      time.sleep(wait_time)

  def screen_size(self, size=None):
    if size is None:
      lines: str = self.shell("wm size")
      lines = lines.rsplit(':', maxsplit=1)[-1]
      width, height = re.findall("(\\d+)", lines)
      return int(width), int(height)
    else:
      return self.shell('wm size ' + size)

  @cached_property
  def screen_width(self):
    return self.screen_size()[0]

  @cached_property
  def screen_height(self):
    return self.screen_size()[1]

  @cached_property
  def swipe_direction(self):
    x, y = self.screen_size()
    halfX = x / 2
    thirdX = x / 3
    two_thirdX = thirdX * 2
    halfY = y / 2
    thirdY = y / 3
    two_thirdY = thirdY * 2
    dirdict = {
      "left": (two_thirdX, halfY, thirdX, halfY),
      "right": (thirdX, halfY, two_thirdX, halfY),
      "up": (halfX, two_thirdY, halfX, thirdY),
      "down": (halfX, thirdY, halfX, two_thirdY),
    }
    return dirdict

  def swipe(self, x1, y1, x2, y2, t=None):
    cmd = "input swipe {} {} {} {}".format(int(x1), int(y1), int(x2), int(y2))
    if t:
      cmd += " {}".format(t)
    return self.shell(cmd)

  def swipe_to(self, direction='up'):
    dirdict = self.swipe_direction
    return self.swipe(*dirdict[direction])

  def check_alive(self):
    if not self.device_alive(2 if self.usb_mode else 3):
      raise DeviceOffline(self.device_id)
    return True

  def adb_cmd(self, *args, **kwargs):
    device_id = self.adb_device_id
    server_port = getattr(self, 'adb_server_port', adb_server_port_for(device_id))
    return run_adb(*args, device_id=device_id, server_port=server_port, **kwargs)

  def forward_list(self, timeout=10):
    ret_code, output = self.adb_cmd("forward", "--list", timeout=timeout)
    if ret_code != 0:
      return []
    ports = []
    for line in output.decode("utf-8", errors="replace").strip().splitlines():
      fields = line.strip().split()
      if len(fields) != 3:
        continue
      s, l, r = fields
      if s == getattr(self, 'adb_device_id', self.device_id):
        ports.append([s, l, r])
    return ports

  def forward(self, local_port, remote, tcp=True, keep=False):
    forward_lock = getattr(self, '_forward_lock', None)
    if forward_lock is None:
      forward_lock = self._forward_lock = threading.RLock()
    with forward_lock:
      if getattr(self, '_forward_closed', False):
        raise RuntimeError(f'device {self.device_id} is closed')
      if tcp:
        local = "tcp:%d" % local_port
      else:
        local = "udp:%d" % local_port
      ret_code, _ = self.adb_cmd("forward", local, remote)
      if ret_code == 0 and not keep:
        self._owned_forward_ports.add(local_port)
      return ret_code

  def connect(self):
    return try_connect(self.device_id)

  def is_online(self):
    server_port = getattr(self, 'adb_server_port', adb_server_port_for(self.device_id))
    devices = list_devices(server_port=server_port)[1]
    return getattr(self, 'adb_device_id', self.device_id) in devices

  def is_adb_root(self):
    un_root = "Permission" in self.shell("rm /data/local/file_test")
    if un_root or "Permission" in self.shell("touch /data/local/file_test"):
      ret, rstr = self.adb_cmd("root")
      if b'cannot run as root in production builds' in rstr:
        return False
      i = 2
      while i > 0:
        if self.is_online():
          break
        time.sleep(1)
        i -= 1
        self.connect()
      else:
        return False
      ret = "Permission" not in self.shell("touch /data/local/file_test")
      return ret
    else:
      return "Permission" not in self.shell("rm /data/local/file_test")

  def su_shell(self, cmd, timeout=10, return_code=False):
    return self.shell(cmd, timeout, True, return_code)

  root_shell = su_shell

  def switch_shell_run(self, cmd, timeout=10):
    on = self.is_selinux_on()
    if on:
      self.setenforce(False)
    try:
      result = self.shell(cmd, timeout)
      return result
    finally:
      if on:
        try:
          self.setenforce(True)
        except:
          pass

  run_as_shell = shell

  def is_shell_root(self):
    touch_result = self.su_shell("touch /data/local/file_test")
    if 'inaccessible' in touch_result:
      return False
    is_not_root = "Permission" in touch_result
    remove_result = self.su_shell("rm /data/local/file_test")
    ret = "Permission" not in remove_result
    return ret

  @cached_property
  def su_file(self):
    su_file = self.shell('which su')
    if su_file:
      return su_file
    for i in ["/system/bin/su", "/system/xbin/su", "/sbin/su", "/system/su", "/system/bin/.ext/su",
      "/system/usr/we-need-root/su", "/data/local/xbin/su", "/data/local/bin/su", "/data/local/su"]:
      ret_code, _ = self.shell('ls ' + i, return_code=True)
      if ret_code == 0:
        return i
    return 'su'

  def check_is_root(self):
    adb_root = self.is_adb_root()
    if adb_root:
      self.shell_user = 'root'
      self.root_shell = self.shell
      if self.sdk_version >= 34:
        self.run_as_shell = self.switch_shell_run
      return True
    shell_root = self.is_shell_root()
    if shell_root:
      self.root_shell = self.su_shell
    return shell_root

  @cached_property
  def is_root(self):
    return self.check_is_root()

  def getprop(self, prop):
    return self.shell(f'getprop {prop}')

  @cached_property
  def debuggable(self):
    return self.shell('getprop ro.debuggable') == '1'

  @cached_property
  def magisk_install_cmd(self):
    res = self.root_shell('which apd')
    if res:
      return 'apd module install'
    else:
      res = self.root_shell('which ksud')
      if res:
        return 'ksud module install'
      return 'magisk --install-module'

  def is_vpn_on(self):
    return 'encap' in self.shell('ifconfig | grep tun0')

  app_agent_updated = False

  @cached_property
  def device_config_path(self):
    device_dir = Configuration.config_dir + "device/"
    os.makedirs(device_dir, exist_ok=True)
    return device_dir + f"device_{self.serial_no}_config.json"

  def save_device_data(self, key, value):
    if 'data' not in self.device_config:
      self.device_config['data'] = {key: value}
      self.update_count += 1
    else:
      old = self.device_config.get('data', {}).get(key)
      if old != value:
        self.device_config['data'][key] = value
        self.update_count += 1

  def pop_device_data(self, key):
    if 'data' in self.device_config:
      data = self.device_config.get('data', {})
      if key in data:
        data.pop(key, None)
        self.update_count += 1

  def reload_data(self):
    cached_property.delete(self, 'device_config')

  def get_device_data(self, key, def_value=None):
    return self.device_config.get('data', {}).get(key, def_value)

  def get_temp_data(self, data_key, def_value=None):
    file_path = f'/data/local/tmp/key_{data_key}'
    try:
      res = self.shell(f'cat {file_path}', timeout=10)
    except:
      return def_value
    if 'No such' in res:
      return def_value
    return res.strip()

  def save_temp_data(self, data_key, value):
    file_path = f'/data/local/tmp/key_{data_key}'
    try:
      self.shell(f'echo {value} > {file_path}', timeout=10)
    except:
      pass

  update_count = 0

  def flush_config(self):
    if self.update_count:
      device_config_path = self.device_config_path
      with open(device_config_path, 'w') as fp:
        json.dump(self.device_config, fp, ensure_ascii=False, indent=1)
      self.update_count = 0

  @cached_property
  def device_config(self):
    device_config_path = self.device_config_path
    if os.path.exists(device_config_path):
      with open(device_config_path, 'r') as fp:
        try:
          device_config = json.load(fp)
        except:
          device_config = {}
    else:
      device_config = {}
    if not device_config:
      lib_name = 'lib' + generate_random_variable_name(min_length=2, max_length=5) + '.so'
      app_agent_name = generate_app_agent_name()
      device_config = {'lib_name': lib_name, 'app_agent_name': app_agent_name,
        'server_port': 'localabstract:' + generate_random_variable_name(min_length=2,
          max_length=8), 'dex_maps': {}, 'data': {}, 'server_port_num': 6000 + random.randint(0, 2000)}
      with open(device_config_path, 'w') as fp:
        json.dump(device_config, fp, ensure_ascii=False, indent=1)
    elif not device_config.get('app_agent_name'):
      # 老版本 device 配置没有这个键（默认值曾是固定名 framework-albatross.jar）：
      # 补一个长随机名并落盘。**不迁移已有的短名**——换名后同一进程会按新路径
      # 再 define 一遍，撞"同名类已定义"（DEX_LOAD_FAIL），需要重启进程。
      device_config['app_agent_name'] = generate_app_agent_name()
      with open(device_config_path, 'w') as fp:
        json.dump(device_config, fp, ensure_ascii=False, indent=1)
    return device_config

  def _agent_dex_dst(self) -> str:
    plugin_dir = Configuration.app_plugin_home
    app_agent_name = Configuration.app_agent_name
    if app_agent_name == 'random':
      app_agent_name = self.device_config['app_agent_name']
    return plugin_dir + app_agent_name

  def _push_agent_dex(self, namespace: str) -> str:
    """推送 namespace 对应的 app agent dex（内容没变则跳过）。

    设备上只有一份 app agent 文件，所以"文件内容属于哪个命名空间"必须被记录
    （见 current_agent_namespace）；按次注入换名时用重建后的副本覆盖它。
    """
    dst = self._agent_dex_dst()
    # 永远走 plan()：它按 payload **实测**命名空间决定"原样推 / 重写后推"。不能用
    # `namespace == Configuration.namespace` 走捷径——配置值与载荷不一致时那样会推
    # 未改写的 canonical dex，却按新命名空间加载（DEX_CLASS_NO_FIND）。
    local = injection_namespace_plan(namespace).app_agent_dex
    # 反检测的 mount 重定位路径把 agent dex 放到 /system_ext/framework 之类目录，
    # 那里需要 system_file/jar 的 SELinux 类型与 owner —— 重定位时记下来的值优先。
    mode = getattr(self, '_agent_dex_mode', '444')
    file_type = getattr(self, '_agent_dex_file_type', None) or self.file_type
    owner = getattr(self, '_agent_dex_owner', None)
    # 切换命名空间（含切回旧缓存命名空间）时目标缓存文件 mtime 可能早于设备上另一命名空间的
    # dex，不能被 downgrade_guard 误拦；仅同命名空间原地覆盖才启用降级守卫。
    same_namespace = (namespace == self.current_agent_namespace())
    status = self.push_file_ex(local, dst, mode=mode, file_type=file_type,
      check=True, owner=owner, downgrade_guard=same_namespace)
    if status == PushStatus.FAILED:
      # 不能记下"这个命名空间"然后拿设备上的旧文件去加载：那会变成 DEX_CLASS_NO_FIND，
      # 而且后续注入会以为设备内容已经对齐。
      raise PluginInjectionError(
        f'failed to push the app agent dex to {dst} (namespace {namespace!r}); '
        'check ALBATROSS_LIB_DOWNGRADE / device write permission / free space')
    if status == PushStatus.UPDATED:
      self.app_agent_updated = True
      self.create_dex_oat_dir(dst)
    self._record_agent_namespace(namespace)
    return dst

  @cached_property
  def agent_dex(self):
    return self._push_agent_dex(Configuration.namespace)

  @property
  def agent_namespace_record(self) -> dict:
    return self.get_device_data('agent_namespace') or {}

  def current_agent_namespace(self) -> str:
    """设备上这份 app agent dex 内容对应的命名空间（载荷变了就回退 resource）。"""
    record = self.agent_namespace_record
    namespace = record.get('namespace')
    if namespace and record.get('source_sha256') == app_agent_source_sha256():
      return namespace
    return Configuration.namespace

  def _record_agent_namespace(self, namespace: str):
    record = {'namespace': namespace, 'source_sha256': app_agent_source_sha256()}
    if self.agent_namespace_record != record:
      self.save_device_data('agent_namespace', record)
      self.flush_config()

  def agent_dex_for(self, namespace=None) -> str:
    """按命名空间取（并推送）app agent dex 的设备路径。"""
    namespace = namespace or self.current_agent_namespace()
    return self._push_agent_dex(namespace)

  def agent_client(self, pid, timeout=8):
    """连到目标进程内的 agent RPC（未注入/连不上返回 None）。"""
    from .inject_client import BaseClient
    try:
      address = self.client.get_address(pid)
    except Exception:
      return None
    if not address:
      return None
    port = self.get_forward_port('localabstract:' + address)
    if not port:
      return None
    try:
      return BaseClient(port, name='agent-%d' % pid, timeout=timeout)
    except Exception as exc:
      logger.warning('cannot connect to the agent RPC of pid %s: %s', pid, exc)
      return None

  def get_agent_namespace(self, pid):
    """进程**实际加载**的框架命名空间（点号形式）；未注入/老 agent/探测失败 -> None。

    判据来自进程内 `get_agent_namespace` RPC（native 返回 `alb_core_class_name()`），
    比"设备记录"可靠：别的客户端/Manager 注入过的进程记录可能是错的。
    老 agent 没有该 handler（NO_HANDLE）时返回 None，调用方按"未知"退回记录。
    """
    from .injection_namespace import namespace_from_core_class
    client = None
    try:
      client = self.agent_client(pid)
      if client is None:
        return None
      core = client.get_agent_namespace()
    except Exception:
      return None
    finally:
      if client is not None:
        try:
          client.close()
        except Exception:
          pass
    return namespace_from_core_class(core)

  def app_rpc_apis(self, pid, timeout=8):
    """目标进程 app RPC 里已注册的 api 名集合；未注入/连不上返回 None。

    **判"注入是否真的成功"必须看这张表**：`inject_albatross` 只起 native 端点，
    `load_plugin` 的 20/21 也可能在 Java 侧没初始化时返回（半初始化 agent / 旧库
    把首次失败记成已加载）。连接失败返回 None（"判定不了"），不要当失败——瞬时的
    adb forward 抖动不代表注入没成功。
    """
    client = self.agent_client(pid, timeout=timeout)
    if client is None:
      return None
    try:
      return set((client.allow_apis or {}).keys())
    except Exception as exc:
      logger.debug('read app rpc api table of pid %s failed: %s', pid, exc)
      return None
    finally:
      try:
        client.close()
      except Exception:
        pass

  def app_agent_ready(self, pid, timeout=8):
    """目标进程 Java 侧 agent 是否真的初始化：True / False / None(判定不了)。

    判据是 `APP_AGENT_PROBE_API` 在不在 app 的 RPC 表里。原生侧返回 20/21 只说明
    装载调用链走完，Java 侧 `loadLibrary` 仍可能失败；旧库还会把失败留下、第二次
    直接回 21。调用方拿到 False 应当按"注入失败"处理（重启进程再注入），而不是
    等业务调用报 `AttributeError: has no rpc api or broadcast: xxx`。
    """
    apis = self.app_rpc_apis(pid, timeout=timeout)
    if apis is None:
      return None
    return APP_AGENT_PROBE_API in apis

  def _app_agent_not_ready_failure(self, pid, detail, stage='verify_agent_api'):
    """把"原生报成功但 Java API 没注册"记成一条失败（半初始化 agent）。"""
    return attach_failure(stage, None, pid=pid, detail=detail,
      hint='agent 半初始化（Java 初始化没完成，或旧库把首次失败记成"已加载"）：'
           '重启目标进程后再注入；修复版载荷（>=14ab42b3）会把这种情况直接报成 '
           'DEX_HALF_INIT')

  def wait_app_api(self, package_or_pid, api, timeout=15.0, interval=0.4):
    """等目标 app 的 RPC 表里出现 api；返回 (ok, apis)。apis 是最后一次读到的集合。

    launch（`add_plugin_rule` + `start_app`）路径的注入发生在 app 冷启动过程里，
    调用方拿不到 `load_plugin` 的返回码——规则只保证"下次启动会注入"。要判"插件真的
    起来了"只能在进程出现后连上去看 API 表。Wifi1 那次 `current_activity` 缺失正是
    拖到业务调用才暴露；launch 流程收尾时应显式等一个该插件特有的 API：

        ok, apis = device.wait_app_api('com.larus.nova', 'current_activity', timeout=20)
        if not ok:
          # 回滚：force-stop + 重新下发规则/重注，或直接报错

    apis 为 None 表示整个窗口都连不上 RPC（进程没起来/没注入）。
    """
    deadline = time.time() + max(0.0, timeout)
    last = None
    while True:
      pids = []
      try:
        if isinstance(package_or_pid, str):
          uid = self.get_package_uid(package_or_pid)
          if uid:
            pids = self.client.get_java_processes_by_uid(uid) or []
        else:
          pids = [package_or_pid]
        pids = [int(p['pid'] if isinstance(p, dict) else p) for p in pids]
      except Exception as exc:
        logger.debug('wait_app_api: resolve pids of %s failed: %s', package_or_pid, exc)
        pids = []
      for pid in pids:
        apis = self.app_rpc_apis(pid)
        if apis is not None:
          last = apis
          if api in apis:
            return True, apis
      if time.time() >= deadline:
        return False, last
      time.sleep(interval)

  def system_server_namespace(self, *, refresh=False):
    """system_server 里**实际加载**的框架命名空间；查不到返回 None。

    判据是运行中系统 agent 的 `get_agent_namespace` RPC（native 返回
    `alb_core_class_name()`），不是核心包 manifest：设备上的核心包可能是别的
    客户端（Manager）用另一个 `manager_namespace` 装的，本地 `resource/` 只代表
    主机载荷。结果按 system_server pid 缓存——重启换 agent 后 pid 变化，缓存
    自动失效；老 agent 没有该 RPC / 连不上时返回 None（调用方用 manifest 兜底
    并告警，不能默认 canonical）。

    只缓存**探测成功**的值：system_server 的 pid 在未注入时同样存在，若把 None 也
    缓存，同一个 pid 内（注入完成前）就永远不再重试，调用方会一直回退 manifest 并
    每次告警。刷新探测失败时保留旧的成功值（同一 pid 的命名空间不会变）。
    """
    try:
      pid = self.client.get_process_pid('system_server')
    except Exception:
      return None
    if not pid:
      return None
    cached = getattr(self, '_system_server_namespace_cache', None)
    if cached is not None and cached[0] == pid and not refresh:
      return cached[1]
    namespace = self.get_agent_namespace(pid)
    if namespace is not None:
      self._system_server_namespace_cache = (pid, namespace)
    return namespace

  def _system_plugin_namespace(self, explicit=None):
    """system 插件要改写到的命名空间（None = canonical，dex 原样加载）。

    优先级：显式 `namespace` > 运行中 system_server 的实测值 > 核心包 manifest >
    canonical（告警）。系统插件和 agent 共享同一个 JVM，目标必须与 agent 实际
    命名空间一致：插件父类 `.../agent/AlbatrossPlugin` 解析不到就是
    `DEX_INIT_FAIL(6)`（插件命名空间与 system_server 侧不一致的经典失败形态）。
    """
    from . import dex_namespace
    if explicit:
      return dex_namespace.validate_namespace(explicit)
    live = self.system_server_namespace()
    if live:
      return live
    from .injection_namespace import manifest_system_namespace
    manifest_ns = manifest_system_namespace()
    if manifest_ns:
      logger.warning(
        'cannot query the running system_server framework namespace (old agent or no '
        'get_agent_namespace RPC); falling back to %r from resource/namespace.json — '
        'pass namespace=... if the device core was installed with another manager_namespace',
        manifest_ns)
      return manifest_ns
    logger.warning(
      'cannot determine the system_server framework namespace (no live agent RPC and no '
      'usable resource/namespace.json); assuming canonical %r — pass namespace=... if '
      'system_server was deployed with a renamed core', dex_namespace.CANONICAL)
    return None

  def agent_namespace_status(self, package=None) -> dict:
    """设备记录 / 设备上的 agent dex / 主机重建产物 / （可选）运行中进程的命名空间。"""
    from .injection_namespace import plan as ns_plan, payload_namespace
    namespace = self.current_agent_namespace()
    plan = ns_plan(namespace)
    dst = self._agent_dex_dst()
    device_md5 = self.get_file_md5(dst)
    host_md5 = file_md5(plan.app_agent_dex)
    status = {
      'namespace': namespace,
      'recorded': self.agent_namespace_record.get('namespace'),
      'resource_namespace': payload_namespace(),
      'device_path': dst,
      'device_md5': device_md5,
      'host_dex': plan.app_agent_dex,
      'host_md5': host_md5,
      'matches': bool(device_md5 and host_md5 and device_md5 == host_md5),
      'live': [],
    }
    if package:
      uid = self.get_package_uid(package)
      processes = self.client.get_java_processes_by_uid(uid) if uid else []
      for item in processes or []:
        pid = int(item['pid'] if isinstance(item, dict) else item)
        status['live'].append({'pid': pid, 'namespace': self.get_agent_namespace(pid)})
    return status

  def set_agent_namespace(self, namespace) -> str:
    """把设备上的 app agent dex 换成 `namespace` 对应内容并更新记录（不动运行中进程）。"""
    from .injection_namespace import plan as ns_plan
    requested = ns_plan(namespace).namespace
    self.agent_dex_for(requested)
    return requested

  def configure_app_agent(self, namespace=None):
    """把 root server 的 app agent 默认值（launch 路径）换成该命名空间。"""
    plan = injection_namespace_plan(namespace or self.current_agent_namespace())
    agent_dex = self.agent_dex_for(plan.namespace)
    return self.client.set_app_agent(agent_dex, None, plan.albatross_class_name,
      plan.agent_class, Configuration.albatross_register_func, self.app_init_flags)

  def get_file_md5(self, filepath):
    """设备侧文件的 md5。

    显式给 ``_MD5_TIMEOUT``（120s）：不传 timeout 时 ``shell`` 会落到 ``run_shell``
    的默认 20s，2GB 文件在慢盘/高负载下读不完就被 kill，这里返回 None，下游只会
    "无法判定"而静默跳过校验（见常量的实测数据）。
    """
    self._last_md5_transport_error = None
    quote = shlex.quote(str(filepath))
    ret: str = self.shell('md5sum ' + quote, timeout=_MD5_TIMEOUT)
    if self._is_transport_error(getattr(self, 'ret_code', 0), ret):
      self._last_md5_transport_error = (getattr(self, 'ret_code', 0), ret)
      return None
    if not ret or 'No such' in ret:
      return None
    if 'permission' in ret.lower():
      ret = self.root_shell('md5sum ' + quote, timeout=_MD5_TIMEOUT)
      if self._is_transport_error(getattr(self, 'ret_code', 0), ret):
        self._last_md5_transport_error = (getattr(self, 'ret_code', 0), ret)
        return None
      if not ret or 'No such' in ret:
        return None
    md5 = ret.split()[0].strip()
    if not md5_pattern.fullmatch(md5):
      # md5sum 缺失/异常输出不能当 md5 用,否则校验恒不一致,会把完好文件误判成损坏
      return None
    return md5

  def device_file_md5_matches(self, dst, expect_md5):
    """设备侧文件 md5 与期望值比对:True/False;None = 设备侧取不到 md5,无法判定。"""
    device_md5 = self.get_file_md5(dst)
    if device_md5 is None:
      return None
    return device_md5 == expect_md5

  def pulled_file_matches(self, src_android, dst_pc):
    """拉取完整性校验:设备侧与本地落盘的 md5 比对。
    True=一致,False=不一致,None=无法判定(目录拉取/任一侧取不到 md5)。"""
    src = str(src_android)
    if src.endswith('/'):
      return None
    try:
      ret_code, _ = self.shell(f'test -d "{src}"', return_code=True)
      if ret_code == 0:
        return None
      local = dst_pc
      if os.path.isdir(dst_pc):
        local = os.path.join(dst_pc, os.path.basename(src))
      local_md5 = file_md5(local)
      device_md5 = self.get_file_md5(src)
    except Exception:
      # 校验通道本身不可用(设备离线等)不判失败,退回旧行为
      return None
    if local_md5 is None or device_md5 is None:
      return None
    return local_md5 == device_md5

  def delete_file(self, file_path):
    self.root_shell('rm -rf {}'.format(shlex.quote(str(file_path))))
    return self.ret_code == 0

  # 客户端会把 resource 目录里的 so/dex 推到设备上(lib、agent dex、插件)。若本地这份
  # 比设备上已有的还旧(典型:resource 目录没跟上最新构建),推上去就是把设备上较新的
  # 部署换回旧的——库与 agent dex 不配套时注入即崩,而旧行为是完全静默的。
  # 推送前做一次降级检查,策略由 ALBATROSS_LIB_DOWNGRADE 控制:
  #   warn(默认) 告警 + 备份设备侧副本后继续推送
  #   refuse     拒绝推送(返回 False,调用方视为"未更新")
  #   allow      不检查,保持旧行为
  # 插件资产（plugin dex/so）不走这里：插件由调用方显式选版本（含回滚），设备上的
  # 文件可能只是别的任务用别的命名空间重写过的同一份插件，mtime 新旧无意义，
  # 见 _push_plugin_asset()。
  # 判据是设备侧文件 mtime 比本地新(adb push 保留 mtime,同一宿主机推的文件可跨端比较)。
  downgrade_exts = ('.so', '.dex', '.jar')

  def device_file_mtime(self, path):
    """设备侧文件 mtime(epoch 秒);文件不存在或取不到返回 None。"""
    out = self.root_shell(f'stat -c %Y "{path}" 2>/dev/null')
    if not out:
      return None
    match = re.search(r'\d{9,}', out)
    return int(match.group(0)) if match else None

  def _push_plugin_asset(self, file, dst, mode=None, file_type=None, check=False):
    """插件资产（dex/so）的推送：显式选定版本，不走"比设备上旧就告警"的降级守卫。

    插件由调用方按文件名/参数显式选版本（含回滚），设备上的文件可能只是另一个任务
    用**另一个命名空间**重写过的同一份插件；重写结果缓存在
    ``~/.cache/albatross/dex-namespace/<v>/<ns-hash>/``，其 mtime 是缓存创建时间，
    不是插件版本时间。按 mtime 比"新旧"只会误报，还会白留一份 ``.bak``。
    框架载荷（lib/agent dex）仍走 check_deploy_downgrade。
    """
    return self.push_file(file, dst, mode=mode, file_type=file_type, check=check,
      downgrade_guard=False)

  def check_deploy_downgrade(self, file, dst):
    """推送前检查是否会把设备上更新的同名文件换成旧的;True = 继续推送。"""
    strategy = os.environ.get('ALBATROSS_LIB_DOWNGRADE', 'warn').strip().lower()
    if strategy == 'allow' or not dst or dst.endswith('/'):
      return True
    if not str(file).endswith(self.downgrade_exts):
      return True
    try:
      local_mtime = int(os.path.getmtime(file))
    except OSError:
      return True
    device_mtime = self.device_file_mtime(dst)
    if device_mtime is None or device_mtime <= local_mtime:
      return True
    if file_md5(file) == self.get_file_md5(dst):
      # 内容与设备上一致:推送本来就是空操作,不必告警
      return True
    fmt = '%Y-%m-%d %H:%M'
    detail = (f'本地 {file} ({time.strftime(fmt, time.localtime(local_mtime))}) 比设备上 {dst} '
              f'({time.strftime(fmt, time.localtime(device_mtime))}) 旧')
    hint = 'resource 目录可能没跟上最新构建,先跑 script/update_resource.py 刷新;确实要推旧版可设 ALBATROSS_LIB_DOWNGRADE=allow'
    if strategy == 'refuse':
      logger.error(f'拒绝推送(会把设备上较新的部署换成旧的): {detail}; {hint}')
      return False
    backup = dst + '.bak'
    self.root_shell(f'cp -f -p "{dst}" "{backup}"')
    logger.warning(f'推送会覆盖设备上更新的文件(已备份到 {backup}): {detail}; {hint}')
    return True

  def _transfer_rate(self):
    """adb 传输的保守吞吐（MiB/s）：无线（tcp）设备比 USB 慢一个量级。"""
    return _PUSH_RATE_USB_MIB_S if getattr(self, 'usb_mode', True) else _PUSH_RATE_TCP_MIB_S

  def _file_transfer_timeout(self, files, fixed=_INSTALL_TIMEOUT_FIXED):
    """按本地文件总体积估超时（秒）；files 可以是单个路径或路径序列。

    stat 失败（路径不存在/是目录）的文件按 0 计，只给固定预算——不要因为估不出来
    就把超时放大成无限。
    """
    if isinstance(files, (str, bytes, os.PathLike)):
      files = [files]
    total = 0
    for path in files:
      try:
        total += os.path.getsize(path)
      except OSError:
        pass
    return _transfer_timeout(total, self._transfer_rate(), fixed)

  # ---- 原子部署 --------------------------------------------------------------
  # 部署目标可能是运行中进程已经 mmap 的 .so/.dex（system_server、已注入的 app）。
  # 任何以 O_TRUNC 打开目标的写法——adb push 直推、cp 覆盖、跨文件系统 mv 退化成
  # copy——都会在截断窗口让 file-backed 页失效（SIGBUS BUS_ADRERR），或在重写后让
  # 进程继续跑"旧重定位 + 新代码"的混合镜像（SIGSEGV）。
  #
  # 统一做法：先把内容写到临时文件（临时文件本身不是被映射对象），校验 md5，
  # 再在**目标同一目录**内 rename。rename 只换目录项，旧 inode 的映射不受影响。
  deploy_rename_marker = '__ALB_ATOMIC_RENAME_OK__'

  @staticmethod
  def _deploy_extra_exprs(path_expr, mode=None, file_type=None, owner=None):
    """生成 chmod/chcon/chown 命令；path_expr 必须是可直接拼进 shell 的表达式。"""
    cmds = []
    if mode:
      cmds.append(f'chmod {mode} {path_expr}')
    if file_type:
      cmds.append(f'chcon u:object_r:{file_type}:s0 {path_expr}')
    if owner:
      cmds.append(f'chown {owner}:{owner} {path_expr}')
    return cmds

  @staticmethod
  def _push_cmd_ok(ret_code, output):
    return ret_code == 0 or (b'pushed' in output and b'error:' not in output)

  @staticmethod
  def _atomic_into_dir_cmd(src, directory):
    """root shell 命令：把 src 原子地放进 directory（同目录临时文件 + rename）。

    只用于 bind.sh 里目标目录落在 /data、无法整目录 bind 的兜底分支；目标文件可能
    正被进程映射，因此不能 `cp src dir/`（同名文件会被 O_TRUNC 就地覆盖）。
    """
    directory = directory.rstrip('/')
    tmp = directory + '/.albatross.tmp.$$'
    target = directory + '/' + os.path.basename(src)
    return f'cp {src} {tmp} && mv -f {tmp} {target} || {{ rm -f {tmp}; false; }}'

  # adb 通道错误的特征输出。命中这些说明命令根本没在设备上执行：此时 `test -w`
  # 失败不能当成"目录不可写"，`adb push` 失败也不能当成"没权限"。设备 WiFi/adb
  # 短暂断连（哪怕只有几秒）时，内容本来就一致的部署会被报成"目标目录既不可写也
  # 无法 root"，上层据此把设备当故障停用；这类失败统一按"设备暂时不可达（可重试）"
  # 处理。
  # 后半段是老版 platform-tools（28.x 等）在 push/sync 中途断链时的措辞，和
  # 新版（37.x）的 `error: closed`/`failed to get feature set` 不是一套字符串。
  _adb_transport_error_markers = (
    'device offline',
    'device still connecting',
    'no devices/emulators found',
    'error: closed',
    'failed to get feature set',
    'protocol fault',
    'connection reset',
    'transport error',
    'failed to connect to',
    'timeout expired while waiting for device',
    "couldn't read from device",
    "couldn't write to device",
    'no response:',
    'failed to read reason',
    'not id_fail',
    'received premature success',
  )

  @classmethod
  def _is_transport_error(cls, ret_code, output):
    """(ret_code, output) 是否表示 adb 通道错误（命令没有在设备上执行）。"""
    if ret_code in (OUT_TIME_CODE, FAULT_CODE):
      return True
    if isinstance(output, bytes):
      output = output.decode('utf-8', errors='replace')
    text = str(output or '').lower()
    if not text:
      return False
    # adb 的 "device 'x' not found" 里 not found 不连续，单独判
    if 'device not found' in text or ('not found' in text and 'device' in text):
      return True
    return any(marker in text for marker in cls._adb_transport_error_markers)

  @staticmethod
  def _short_output(output, limit=160):
    """把 adb 输出压成一行、限长，便于写进日志。"""
    if isinstance(output, bytes):
      output = output.decode('utf-8', errors='replace')
    text = ' '.join(str(output or '').split())
    return text[:limit] + '…' if len(text) > limit else text

  @classmethod
  def _failure_detail(cls, ret_code, output):
    """把一次命令失败压成一句可读的原因。

    通用形态是 `... failed to copy '<src>' to '<dst>': <reason>` /
    `mv: bad '<path>': Permission denied`：两段长路径对排查没用，真正有用的是
    reason（`couldn't read from device`、`remote Permission denied`…）。取不到
    reason 再退回整段（限长）。以前直接截整段，路径一长就把 reason 截成
    `couldn't read fr…`，日志没法看。
    """
    if isinstance(output, bytes):
      output = output.decode('utf-8', errors='replace')
    text = ' '.join(str(output or '').split())
    if not text:
      return f'exit {ret_code}'
    if "': " in text:
      text = text.rsplit("': ", 1)[1].strip() or text
    return cls._short_output(text, limit=160)

  def _shell_probe(self, cmd):
    """执行探针命令，返回 (ret_code, output, unreachable)。

    unreachable=True 表示命令没有在设备上执行（adb 通道错误/超时/异常），返回值
    不是设备上的答案：调用方不能据此判断权限（`test -w` 返回非 0 ≠ 目录不可写）。
    """
    try:
      ret = self.shell(cmd, return_code=True)
    except Exception as e:
      return 1, str(e), True
    if isinstance(ret, tuple):
      ret_code, output = ret
    else:
      # 极少数旧 mock/子类仍返回裸字符串：无法判定退出码，按失败处理（fail-closed）。
      ret_code, output = 1, ret
    return ret_code, output, self._is_transport_error(ret_code, output)

  def _shell_ret(self, cmd):
    """执行一条 shell 命令并拿到 (return_code, output)；异常按非 0 处理。"""
    ret_code, output, _ = self._shell_probe(cmd)
    return ret_code, output

  def _shell_dir_writable(self, dst):
    """目标目录对当前 shell 用户可写吗。

    True/False 是设备上 `test -w` 的答案（目录不存在按不可写处理，交给 root 路径
    建目录）；None = adb 通道错误/超时，答案不可信，不能当成"不可写"。
    """
    directory = os.path.dirname(dst) or '/'
    ret_code, output, unreachable = self._shell_probe(
      f'test -w {shlex.quote(directory)}')
    if unreachable:
      logger.warning(f'无法判断 {directory} 是否可写（adb 通道错误: '
                     f'{self._short_output(output) or ret_code}）')
      return None
    return ret_code == 0

  def _remove_shell_path(self, path):
    try:
      self.shell('rm -f ' + shlex.quote(path))
    except Exception:
      pass

  def _remove_root_path(self, path):
    try:
      self.root_shell('rm -f ' + shlex.quote(path))
    except Exception:
      pass

  def _root_probe(self, cmd, timeout=10):
    """同 _shell_probe，但走 root_shell（su）。

    裸字符串返回（旧 mock/子类）按"非空即成功"处理，与 root_shell 的历史用法一致。
    """
    try:
      ret = self.root_shell(cmd, timeout=timeout, return_code=True)
    except Exception as e:
      return 1, str(e), True
    if isinstance(ret, tuple):
      ret_code, output = ret
    else:
      ret_code, output = (0 if ret else 1), ret
    return ret_code, output, self._is_transport_error(ret_code, output)

  @staticmethod
  def _preserve_target_attrs_expr(dst_expr, tmp_expr, mode, owner):
    """显式 mode/owner 未给时，把**已有目标文件**的权限/属主带到临时文件上。

    adb push 的落点是 0644 shell:shell；`cp -p` 只是把这个落点属性搬到 tmp。
    旧实现下没传 mode/owner 的调用会把目标从原 mode/owner 改成 0644/shell——与旧的
    `adb push` 覆盖语义（O_TRUNC 保留 inode 属性）不一致，调用方要的是"只换内容"。
    toybox 的 chmod/chown 没有 `--reference`，用 `stat -c` 取值；目标不存在时返回 0；
    目标存在但 stat/chmod/chown 任一失败时返回非 0（且不使用 `exit`，避免内嵌进
    `{ ... || true; }` 时提前终止外层 shell），由调用方决定回退 root 或 best-effort 放行。
    """
    if mode is not None and owner is not None:
      return ''
    parts = ['rc=0']
    if mode is None:
      parts.append(
        f'{{ m=$(stat -c %a {dst_expr} 2>/dev/null) && [ -n "$m" ] && chmod "$m" {tmp_expr}; }} || rc=1'
      )
    if owner is None:
      parts.append(
        f'{{ o=$(stat -c %u:%g {dst_expr} 2>/dev/null) && [ -n "$o" ] && chown "$o" {tmp_expr}; }} || rc=1'
      )
    parts.append('[ "$rc" -eq 0 ]')
    return f'if [ -e {dst_expr} ]; then ' + '; '.join(parts) + '; fi'

  def _push_atomic_shell_writable(self, file, dst, md5_dst, timeout, mode=None, file_type=None,
      owner=None):
    """目标目录 shell 可写：同目录临时文件 + md5 校验 + 同目录 rename。

    返回 (status, unreachable, detail)：status 为 PushStatus.UPDATED/FAILED，或 None
    表示这条路径不可用（调用方可以再试 root 路径，但绝不能退回 adb push 直推目标）；
    unreachable=True 表示失败原因是 adb 通道错误（设备暂时不可达），不是权限/校验
    问题；detail 是失败原因（含 adb 输出片段），写进最终日志。
    """
    suffix = f'{md5_dst[:8]}.{os.getpid()}.{random.randrange(1 << 32):08x}'
    tmp = f'{dst}.tmp.{suffix}'
    ret_code, s = self.adb_cmd('push', file, tmp, timeout=timeout)
    if not self._push_cmd_ok(ret_code, s):
      detail = self._failure_detail(ret_code, s)
      logger.warning(f'push {file} -> {tmp} 失败({detail});清理临时文件')
      self._remove_shell_path(tmp)
      return None, self._is_transport_error(ret_code, s), detail
    # 临时文件可能被截断/丢尾；内容不对就不能 rename 到目标。设备侧读不到 md5
    # 同样视为失败：不能把"没有校验过"的内容换成目标。通道断连归并为 unreachable=True。
    self._last_md5_transport_error = None
    try:
      staged_ok = self.device_file_md5_matches(tmp, md5_dst) is True
    except DeviceOffline as e:
      self._remove_shell_path(tmp)
      return None, True, f'adb 通道错误({self._short_output(e)})'
    if not staged_ok:
      md5_err = getattr(self, '_last_md5_transport_error', None)
      if md5_err is not None:
        detail = f'adb 通道错误({self._failure_detail(md5_err[0], md5_err[1])})'
        logger.warning(f'push {file} -> {tmp} md5 校验断连({detail});清理临时文件')
        self._remove_shell_path(tmp)
        return None, True, detail
      detail = '临时文件 md5 不一致/不可读'
      logger.warning(f'push {file} -> {tmp} {detail};清理后重试 root 路径')
      self._remove_shell_path(tmp)
      return None, False, detail
    preserve = self._preserve_target_attrs_expr(shlex.quote(dst), shlex.quote(tmp),
        mode, owner)
    # 显式 mode/file_type/owner 必须在 rename 之前施在 tmp 上，避免 rename→chmod/chcon
    # 之间出现权限/SELinux 窗口；若需要 root 执行，与 rename 合并或先于 rename 完成。
    extra_cmds = self._deploy_extra_exprs(shlex.quote(tmp), mode, file_type, owner)
    mv_cmd = f'mv -f {shlex.quote(tmp)} {shlex.quote(dst)}'
    root_available = None
    if extra_cmds:
      try:
        root_available = bool(self.is_root)
      except DeviceOffline as e:
        self._remove_shell_path(tmp)
        return None, True, f'adb 通道错误({self._short_output(e)})'

    used_root = False
    if extra_cmds and root_available:
      # 显式属性需 root 执行且 root 可用：直接单次 root 命令完成 preserve + extras + mv，
      # 避免先 root chown/chcon 导致随后普通 shell mv 被拒、白多一次 su 往返。
      root_steps = []
      if preserve:
        root_steps.append('{ ' + preserve + ' || true; }')
      root_steps.append('{ ' + '; '.join(f'{c} || true' for c in extra_cmds) + '; }')
      root_steps.append(mv_cmd)
      ret_code, s, unreachable = self._root_probe(' && '.join(root_steps))
      used_root = True
    else:
      preserve_ran = False
      preserve_failed = False
      if preserve:
        # best-effort：保留旧目标的 mode/owner（显式值由下面的 extras 覆盖）
        ret_code, s, unreachable = self._shell_probe(preserve)
        if unreachable:
          detail = f'adb 通道错误({self._failure_detail(ret_code, s)})'
          logger.warning(f'保留 {dst} 原有 mode/owner 时断连({detail});清理临时文件')
          self._remove_shell_path(tmp)
          return None, True, detail
        preserve_ran = True
        if ret_code != 0:
          preserve_failed = True
      if extra_cmds:
        try:
          self.root_shell(';'.join(extra_cmds))
        except DeviceOffline as e:
          self._remove_shell_path(tmp)
          return None, True, f'adb 通道错误({self._short_output(e)})'
      if preserve_failed and root_available is None:
        try:
          root_available = bool(self.is_root)
        except DeviceOffline as e:
          self._remove_shell_path(tmp)
          return None, True, f'adb 通道错误({self._short_output(e)})'
      if preserve_failed and root_available:
        # shell 侧属性继承失败（如原目标属 root:root）且有 root：直接由 root 完成
        # preserve + mv，避免普通 shell mv 成功却静默丢掉原 root:root 属主。
        logger.info(f'保留 {dst} 原有 mode/owner 需 root，改用 root 保留属性并 rename')
        root_steps = ['{ ' + preserve + ' || true; }', mv_cmd]
        ret_code, s, unreachable = self._root_probe(' && '.join(root_steps))
        used_root = True
      else:
        if preserve_failed:
          logger.warning(f'保留 {dst} 原有 mode/owner 失败（继续部署）')
        ret_code, s, unreachable = self._shell_probe(mv_cmd)
        if ret_code != 0 and not unreachable:
          # 目标可能被 chcon 成自定义 SELinux 类型（客户端自己的 file_type 部署过），
          # shell 域的 rename 会被拒（mv: bad ...: Permission denied）。临时文件已经
          # 推好并校验过，直接让 root 在同一目录完成属性继承 + rename，不用重推。
          if root_available is None:
            try:
              root_available = bool(self.is_root)
            except DeviceOffline as e:
              self._remove_shell_path(tmp)
              return None, True, f'adb 通道错误({self._short_output(e)})'
          if root_available:
            logger.info(f'临时文件 {tmp} 同目录 rename 被拒'
                        f'({self._failure_detail(ret_code, s)})，改用 root rename')
            root_steps = []
            if preserve and (preserve_failed or not preserve_ran):
              root_steps.append('{ ' + preserve + ' || true; }')
            root_steps.append(mv_cmd)
            ret_code, s, unreachable = self._root_probe(' && '.join(root_steps))
            used_root = True
    if ret_code != 0:
      detail = f'同目录 rename 失败({self._failure_detail(ret_code, s)})'
      logger.warning(f'临时文件 {tmp} {detail};清理后重试 root 路径')
      if used_root:
        # root 路径可能已对 tmp 执行 chcon/chown，shell 域 unlink 可能被 SELinux 拒绝
        self._remove_root_path(tmp)
      else:
        self._remove_shell_path(tmp)
      return None, unreachable, detail
    matched = self.device_file_md5_matches(dst, md5_dst)
    if matched is False:
      logger.error(f'push {file} -> {dst} 失败:rename 后落点内容不完整')
      return PushStatus.FAILED, False, 'rename 后落点内容不完整'
    if matched is None:
      logger.warning(f'{dst} 落点无法读取 md5；临时文件已校验并同目录 rename，按成功处理')
    return PushStatus.UPDATED, False, ''

  def _push_atomic_root(self, file, dst, md5_dst, timeout, mode=None, file_type=None, owner=None):
    """目标目录只有 root 可写：/data/local/tmp 暂存 → root 在目标同目录 cp+rename。

    跨文件系统的 `mv` 会退化成 copy（O_TRUNC），所以最后一步必须是目标同目录内的
    rename。临时名 `.tmp.$$` 由目标 shell 展开（每个 su shell 唯一）；cp 出来的临时
    文件不是被映射对象，对它 chmod/chcon/chown 不会影响旧 inode。

    返回 (status, unreachable, detail)：status 为 PushStatus，或 None 表示这条路径
    不可用（detail 是原因）；unreachable=True 表示失败原因是 adb 通道错误（设备暂时
    不可达），None 表示这条路径没碰设备（root 不可用），调用方应沿用别处的判定。

    残余（已知，未修）：rename 前没有 fsync（掉电可能丢新内容）；SIGKILL 落在
    push/cp 与 mv 之间会留下 `.tmp.*`/staging 文件（仅失败路径会清理）。
    """
    try:
      root_available = bool(self.is_root)
    except DeviceOffline as e:
      # 没缓存过的 is_root 探测本身就要走 adb shell；通道断了它会先抛，这里按
      # "暂时不可达"归并，避免上层只看到一句没有上下文的 DeviceOffline。
      return None, True, f'adb 通道错误({self._short_output(e)})'
    if not root_available:
      return None, None, 'root 不可用（adb root/su 都不可用）'
    suffix = f'{os.getpid()}.{random.randrange(1 << 32):08x}'
    staging = f'/data/local/tmp/{md5_dst}.{suffix}'
    try:
      self.root_shell('rm -f ' + shlex.quote(staging))
    except Exception:
      pass
    ret_code, s = self.adb_cmd('push', file, staging, timeout=timeout)
    if not self._push_cmd_ok(ret_code, s):
      detail = self._failure_detail(ret_code, s)
      logger.error(f'push {file} -> {staging} 失败({detail});未执行替换')
      self._remove_root_path(staging)
      return None, self._is_transport_error(ret_code, s), detail
    self._last_md5_transport_error = None
    try:
      staged_ok = self.device_file_md5_matches(staging, md5_dst) is True
    except DeviceOffline as e:
      self._remove_root_path(staging)
      return None, True, f'adb 通道错误({self._short_output(e)})'
    if not staged_ok:
      md5_err = getattr(self, '_last_md5_transport_error', None)
      if md5_err is not None:
        detail = f'adb 通道错误({self._failure_detail(md5_err[0], md5_err[1])})'
        logger.error(f'push {file} -> {staging} md5 校验断连({detail}),不执行替换')
        self._remove_root_path(staging)
        return None, True, detail
      detail = '暂存文件 md5 不一致/不可读'
      logger.error(f'push {file} -> {staging} {detail},不执行替换')
      self._remove_root_path(staging)
      return None, False, detail
    directory = os.path.dirname(dst) or '/'
    # 注意不要 shlex.quote 整个 "dst.tmp.$$"：那会把 $$ 变成字面量。只 quote dst，
    # 再把 .tmp.$$ 拼在引号外，由目标 shell 展开。
    tmp_expr = shlex.quote(dst) + '.tmp.$$'
    # -p 保留 adb push 落点的 mtime：downgrade_guard 按 mtime 判断"设备上更新"，
    # 换成 cp 后若把 mtime 改成部署时刻，后续每次正常升级都会被误判成降级。
    install = f'cp -f -p {shlex.quote(staging)} {tmp_expr}'
    preserve = self._preserve_target_attrs_expr(shlex.quote(dst), tmp_expr, mode, owner)
    if preserve:
      # cp -p 带的是 adb push 落点属性；再把旧目标的 mode/owner 带回来（best-effort）
      install += ' && { ' + preserve + ' || true; }'
    extras = self._deploy_extra_exprs(tmp_expr, mode, file_type, owner)
    if extras:
      # 保持旧语义：chmod/chcon/chown 失败不阻断部署（chcon 类型在部分 ROM 上不存在）。
      install += ' && { ' + '; '.join(f'{cmd} || true' for cmd in extras) + '; }'
    install += f' && mv -f {tmp_expr} {shlex.quote(dst)}'
    command = (
      f'mkdir -p {shlex.quote(directory)}; '
      f'{install} || {{ rm -f {tmp_expr}; exit 1; }}; '
      f'echo {self.deploy_rename_marker}'
    )
    try:
      result = self.root_shell(command, timeout=timeout)
      ret_code = getattr(self, 'ret_code', 0)
    except Exception as e:
      self._remove_root_path(staging)
      return None, True, f'adb 通道错误({self._short_output(e)})'
    if self.deploy_rename_marker not in str(result or ''):
      detail = self._failure_detail(getattr(self, 'ret_code', 0), result)
      logger.error(f'push {file} -> {dst} 失败:root 同目录 cp+rename 未完成({detail})')
      self._remove_root_path(staging)
      return None, self._is_transport_error(ret_code, result), detail
    matched = self.device_file_md5_matches(dst, md5_dst)
    if matched is False:
      logger.error(f'push {file} -> {dst} 失败:rename 后落点内容不完整')
      self._remove_root_path(staging)
      return PushStatus.FAILED, False, 'rename 后落点内容不完整'
    if matched is None:
      logger.warning(f'{dst} 落点无法读取 md5；暂存文件已校验并同目录 rename，按成功处理')
    self._remove_root_path(staging)
    return PushStatus.UPDATED, False, ''

  def push_file(self, file, dst, check=False, mode=None, file_type=None, owner=None, timeout=None,
      downgrade_guard=True):
    """True = 设备上的文件内容本次被更新（历史语义）。三态判断用 push_file_ex。

    设备暂时不可达时抛 DeviceOffline（与 push_file_ex 一致）。

    ``timeout=None``（默认）按文件体积估算（见 ``_transfer_timeout``）：固定 120s 对
    大 apk 一定不够，会把正常传输杀掉。
    """
    status = self.push_file_ex(file, dst, check=check, mode=mode, file_type=file_type, owner=owner,
      timeout=timeout, downgrade_guard=downgrade_guard)
    return status == PushStatus.UPDATED

  def push_file_ex(self, file, dst, check=False, mode=None, file_type=None, owner=None, timeout=None,
      downgrade_guard=True):
    """推送文件并返回 PushStatus；设备暂时不可达时抛 DeviceOffline（可重试）。

    失败分三类：源文件缺失/降级守卫拒绝 → FAILED；目标目录既不可写又没有 root →
    FAILED（拒绝 adb push 直推，见下）；adb 通道错误/超时 → DeviceOffline —— 命令
    根本没在设备上执行，不能记成"没权限"，也不能让上层把它当设备永久故障（应重连
    后重试）。
    """
    if not os.path.exists(file):
      return PushStatus.FAILED
    if timeout is None:
      timeout = self._file_transfer_timeout(file)
    if downgrade_guard and not self.check_deploy_downgrade(file, dst):
      return PushStatus.FAILED
    md5_dst = file_md5(file)
    if dst[-1] == "/":
      dst += os.path.basename(file)
    extra_cmds = self._deploy_extra_exprs(shlex.quote(dst), mode, file_type, owner)
    if not md5_dst:
      return PushStatus.FAILED
    md5_current = False
    if check or os.stat(file).st_size > 8192:
      md5_current = self.get_file_md5(dst)
      if md5_dst == md5_current:
        if extra_cmds:
          self.root_shell(';'.join(extra_cmds))
        return PushStatus.UNCHANGED
    # 部署目标可能是正被进程映射的 so/dex：永远先把内容写到临时文件、校验、再
    # rename，不能 adb push 直推 dst（O_TRUNC 会让映射页 SIGBUS）。
    shell_writable = self._shell_dir_writable(dst)
    # None = adb 通道错误，探测结果不可信；先按"未知"记着，root 路径真碰到设备后
    # 再以它为准（root 不可用时保留这里的判定）。
    unreachable = shell_writable is None
    shell_detail = ''
    if shell_writable:
      status, path_unreachable, shell_detail = self._push_atomic_shell_writable(
        file, dst, md5_dst, timeout, mode, file_type, owner)
      if status is not None:
        return status
      unreachable = path_unreachable
    status, root_unreachable, root_detail = self._push_atomic_root(
      file, dst, md5_dst, timeout, mode, file_type, owner)
    if status is not None:
      return status
    if root_unreachable is not None:
      unreachable = root_unreachable
    detail = '; '.join(part for part in (
      f'shell 路径: {shell_detail}' if shell_detail else '',
      f'root 路径: {root_detail}' if root_detail else '') if part)
    suffix = f'（{detail}）' if detail else ''
    if unreachable:
      logger.error(f'push {file} -> {dst} 失败:设备暂时不可达（adb 通道错误，可重试，'
                   f'本次未改动设备）{suffix}')
      raise DeviceOffline(self)
    logger.error(f'push {file} -> {dst} 失败:目标目录既不可写也无法 root;'
                 f'拒绝退回 adb push 直推(会截断映射中的 so){suffix}')
    return PushStatus.FAILED

  def pidofs(self, cmd_line):
    pids = []
    ret_code, ret = self.shell(f'ps -ef | grep "{cmd_line}"')
    if ret:
      ret = ret.decode()
      lines = ret.split('\n')
      for line in lines:
        if not line:
          continue
        if 'grep ' in line:
          continue
        pids.append(line.split(maxsplit=2)[1])
    return pids

  def pidof(self, process_name):
    s = self.shell('pidof ' + process_name)
    if s:
      return [int(i) for i in s.split()]
    return []

  def kill_process(self, process, reason=None, reboot_count: int = 0):
    pids = self.pidof(process)
    if pids:
      if reboot_count and len(pids) >= reboot_count:
        self.reboot(f'{self.device_id} find much process {process}:{pids}')
        return
      for pid in pids:
        self.kill_pid(pid)
      if not reason:
        logger.info(f'{self.device_id} kill {process} {pids}')
      else:
        logger.info(f'{self.device_id} kill {process}:{pids} by {reason}')
    return pids

  def kill_pid(self, pid, sig=9):
    if pid:
      self.root_shell(f"kill -{sig} {pid}")

  def __on_close(self, client):
    cached_property.delete(self, 'client')
    self._remove_forward_if_unused(getattr(client, 'port', None))
    invalidate_device_health(self.device_id, 'rpc_client_closed')
    logger.info('albatross server disconnected')

  def _remove_forward_if_unused(self, port, timeout=10):
    if port is None or getattr(self, '_closing', False):
      return False
    forward_lock = getattr(self, '_forward_lock', None)
    if forward_lock is None:
      forward_lock = self._forward_lock = threading.RLock()
    with forward_lock:
      if port not in self._owned_forward_ports:
        return False
      for attr in ('client', 'system_server_client', 'system_server_subscriber'):
        other = cached_property.get(self, attr)
        if other is cached_property.nil_value or other is None:
          continue
        if getattr(other, 'port', None) == port and getattr(other, 'sock', None):
          return False
      return self.remove_forward_port(port, timeout=timeout)

  def _cleanup_failed_forward(self, port, reason):
    try:
      removed = self._remove_forward_if_unused(port, timeout=2)
      if removed:
        logger.info('removed unused forward tcp:%s after %s on %s', port, reason, self.device_id)
    except Exception:
      logger.warning('failed to remove forward tcp:%s after %s on %s', port, reason, self.device_id)

  def close_rpc_clients(self):
    """Close cached local sockets without issuing device-scoped adb commands."""
    self.reconnect = False
    self._closing = True
    cached_clients = []
    for attr in ('system_server_subscriber', 'system_server_client', 'client'):
      client = cached_property.pop(self, attr)
      if client is not cached_property.nil_value and client is not None:
        cached_clients.append(client)
    forward_lock = getattr(self, '_forward_lock', None)
    if forward_lock is None:
      forward_lock = self._forward_lock = threading.RLock()
    keep_forwards = bool(getattr(self, 'keep_forwards', False))
    with forward_lock:
      ports = set() if keep_forwards else set(self._owned_forward_ports)
    try:
      for client in cached_clients:
        port = getattr(client, 'port', None)
        if port is not None and not keep_forwards:
          ports.add(port)
        callbacks = getattr(client, 'on_close_callbacks', None)
        if isinstance(callbacks, dict):
          callbacks.clear()
        try:
          client.shutdown()
        except Exception:
          try:
            client.close()
          except Exception:
            pass
    finally:
      self._closing = False
    return ports

  def cleanup_forwards(self, ports=None, timeout=None):
    """Best-effort cleanup for forwards whose local ports are already known."""
    ports = set(self._owned_forward_ports if ports is None else ports)
    forward_lock = getattr(self, '_forward_lock', None)
    if forward_lock is None:
      forward_lock = self._forward_lock = threading.RLock()
    with forward_lock:
      for port in ports:
        try:
          if timeout is None:
            removed = self.remove_forward_port(port)
          else:
            removed = self.remove_forward_port(port, timeout=timeout)
          if removed is not False:
            try:
              owned_port = port if isinstance(port, int) else int(str(port).split(':', 1)[1])
              self._owned_forward_ports.discard(owned_port)
            except (TypeError, ValueError, IndexError):
              pass
        except Exception:
          # remove_forward_port deliberately keeps failed ports owned. Keep
          # cleanup best-effort so one bad transport does not block others.
          continue

  def prevent_new_forwards(self):
    forward_lock = getattr(self, '_forward_lock', None)
    if forward_lock is None:
      forward_lock = self._forward_lock = threading.RLock()
    with forward_lock:
      self._forward_closed = True

  def is_closed(self):
    return self._forward_closed

  def close(self):
    """Close cached RPC clients and remove all forwards owned by this device."""
    self.prevent_new_forwards()
    ports = self.close_rpc_clients()
    self.cleanup_forwards(ports)
    if not getattr(self, 'keep_forwards', False):
      try:
        self.remove_albatross_port()
      except Exception:
        pass

  def setenforce(self, on=False):
    if on:
      self.root_shell("setenforce 1")
    else:
      self.root_shell("setenforce 0")

  def is_selinux_on(self):
    return self.shell('getenforce') == 'Enforcing'

  @cached_property
  def support_32(self):
    return not not self.pidof('zygote')

  @cached_property
  def file_type(self):
    if self.is_selinux_on():
      # 类型名跟载荷同源：obf 构建的 file prefix 是派生的（native 策略里定义/授权
      # 的就是 `<prefix>_file`），写死 albatross_file 会让 chcon 指向不存在的类型，
      # 失败又被 root_shell 吞掉（见 obfuscation_literals.file_type）。
      return Configuration.selinux_file_type
    return None

  @cached_property
  def cpu_temp_path(self):
    expect_path = '/sys/class/thermal/thermal_zone5/'
    res = self.root_shell('cat ' + expect_path + 'type')
    if 'cpu' in res:
      return expect_path + 'temp'
    for i in range(0, 10):
      if i == 5:
        continue
      expect_path = f'/sys/class/thermal/thermal_zone{i}/'
      res = self.root_shell('cat ' + expect_path + 'type')
      if 'cpu' in res:
        return expect_path + 'temp'
    return None

  def get_cpu_temp(self):
    temp_path = self.cpu_temp_path
    if not temp_path:
      return 0
    v = self.root_shell('cat ' + temp_path)
    try:
      res = int(v)
      if res > 1000:
        return res // 1000
      return res
    except:
      return 0

  @cached_property
  def copy_script(self):
    file_path = os.path.dirname(__file__) + "/copy_with_selinux.sh"
    dst = '/data/local/tmp/copy_with_selinux.sh'
    self.push_file(file_path, dst, mode=700, owner='root')
    return dst

  def get_battery_level(self):
    result = self.shell('dumpsys battery | grep level')
    return int(result.split(':')[1])

  def kill_client(self, reason=None):
    if self.kill_process(os.path.basename(Configuration.server_dst_path), reason):
      # server 进程没了，它内存里的插件环境也跟着没了（见 init_plugin_env 的缓存说明）
      self._invalidate_plugin_env('server killed by kill_client')

  albatross_client_impl = AlbatrossClient
  enable_kpm = True
  hide_file = False

  def get_client(self) -> AlbatrossClient:
    if not self.is_root:
      raise DeviceNotRoot(self)
    server_dst_basename = Configuration.server_dst_path
    server_dst_path = '/data/local/tmp/' + server_dst_basename
    server_port = Configuration.server_port
    if server_port == 'random':
      # res = re.findall(r'albatross_server (\w+)', self.shell('ps -ef | grep albatross_server'))
      # if res and res[0] and len(res) < 16:
      #   server_port = 'localabstract:' + res[0]
      # else:
      server_port = self.device_config.get('server_port', 'localabstract:albatross_manager')
    if self.usb_mode or not os.environ.get('ALBATROSS_SOCKET_CONNECT'):
      # Allocate the forward only after the device files and libraries have
      # been prepared; failures in those steps must not leave a stale rule.
      local_port = None
      host = '127.0.0.1'
    else:
      host = self.connect_ip
      try:
        server_port = int(server_port)
      except:
        pids = self.root_shell('ps -ef | grep ' + server_port.split(':')[-1])
        if pids and server_dst_basename in pids:
          pids = pids.splitlines()
          for pid in pids:
            if server_dst_basename not in pid:
              continue
            pid = pid.split()[1]
            self.kill_pid(pid)
            logger.info(f'kill {self.device_id} old client {server_port}')
        server_port = self.device_config.get('server_port_num', 7000)
      local_port = server_port
    device_abi = self.cpu_abi
    server_file, abi_lib, abi_lib32 = Configuration.get_server_path(device_abi)
    assert os.path.exists(server_file), server_file
    update = self.push_file(server_file, server_dst_path, check=True, mode='500', owner='root')
    lib_dir = Configuration.lib_path + self.abi_lib_name + '/'
    server_lib_dst = lib_dir + lib_origin_name
    update += self.push_file(abi_lib, server_lib_dst, file_type=self.file_type)
    self.lib_dir = lib_dir
    lib_name = Configuration.lib_name
    device_id = self.device_id
    if lib_name == 'random':
      lib_name = self.device_config['lib_name']
    app_lib_dst = lib_dir + lib_name
    self.lib_dst = app_lib_dst
    if app_lib_dst != server_lib_dst:
      self.push_file(abi_lib, app_lib_dst, mode='644', file_type=self.file_type)
    lib_dst_32 = None
    lib_src_32 = None
    if abi_lib32 and self.support_32:
      lib_src_32, abi32_name = abi_lib32
      if os.path.exists(lib_src_32):
        self.lib32_dir = Configuration.lib_path + abi32_name + "/"
        lib_dst_32 = self.lib32_dir + lib_name
        self.push_file(lib_src_32, lib_dst_32, mode='644', file_type=self.file_type)
        self.lib32_dst = lib_dst_32

    if local_port is None:
      local_port = self.get_forward_port(server_port)
      if local_port is None:
        raise RuntimeError(f'failed to allocate adb forward for {self.device_id}')

    def sync_lib():
      if self.anti_detection:
        if not self.enable_kpm:
          support_kpm = False
        else:
          support_kpm = client.support_extend_kpm()
          if not support_kpm and self.load_kpm_impl:
            try:
              self.load_kpm_impl(self, client)
              support_kpm = client.support_extend_kpm()
            except:
              pass
        self.support_kpm = support_kpm
        if self.sdk_version >= 29 and not support_kpm and self.hide_file:
          owner = 'root'
          lib_file_type = 'system_lib_file'
          jar_file_type = 'system_file'
          ori_file_md5 = self.get_file_md5(app_lib_dst)
          mount_path_dirs = ['/system_ext/', '/system/product/', '/vendor/']
          mount_path_dir = None
          libs = []
          for m_dir in mount_path_dirs:
            ret_code, ret_str = self.shell('ls -al ' + m_dir, return_code=True)
            if ret_code == 0:
              exists = []
              for i in ['lib64', 'lib']:
                ret_code, ret_str = self.shell('ls -Zd ' + m_dir + i, return_code=True)
                if ret_code != 0:
                  continue
                res = re.findall('u:object_r:(\\w+):s0', ret_str)
                exists.append(i)
                if res:
                  lib_file_type = res[0]
                  break
              if exists:
                ret_code, ret_str = self.shell('ls -Zd ' + m_dir + 'framework', return_code=True)
                if ret_code == 0:
                  res = re.findall('u:object_r:(\\w+):s0', ret_str)
                  if res:
                    jar_file_type = res[0]
                    if len(res) < 10:
                      libs.append('framework')
                  else:
                    libs.append('framework')
                mount_path_dir = m_dir
                break
          else:
            if Configuration.mount_path.startswith('/data/'):
              mount_path_dir = Configuration.mount_path
            owner = 'system'
          if mount_path_dir:
            use_nsenter = '/system/' in mount_path_dir or '/vendor/' in mount_path_dir
            # use_nsenter = True
            # if 'vendor' in mount_path_dir:
            #   lib_file_type = 'vendor_file'
            #   jar_file_type = 'vendor_framework_file'
            cmds = []
            new_lib_dst_32 = None
            if '64' in self.cpu_abi:
              libs.append('lib64')
              new_app_lib_dst = mount_path_dir + 'lib64/' + lib_name
              if lib_dst_32:
                new_lib_dst_32 = mount_path_dir + 'lib/' + lib_name
                libs.append('lib')
            else:
              new_app_lib_dst = mount_path_dir + 'lib/' + lib_name
              libs.append('lib')

            agent_dex = self.agent_dex
            dex_lib_dir = mount_path_dir + "framework/"
            new_agent_dex = dex_lib_dir + os.path.basename(agent_dex)

            def check_file():
              new_file_md5 = self.get_file_md5(new_app_lib_dst)
              dirname = os.path.dirname(new_app_lib_dst)
              if ori_file_md5 == new_file_md5:
                self.lib_dst = new_app_lib_dst
                self.mount_paths[dirname] = True
                self.lib_dir = dirname + "/"
              elif self.push_file(abi_lib, new_app_lib_dst, mode='644', file_type=lib_file_type, owner=owner):
                self.lib_dst = new_app_lib_dst
                self.mount_paths[dirname] = True
                self.lib_dir = dirname + "/"
              if lib_dst_32:
                path_dir = os.path.dirname(new_lib_dst_32)
                if self.get_file_md5(lib_dst_32) == self.get_file_md5(new_lib_dst_32):
                  self.lib32_dst = new_lib_dst_32
                  self.lib32_dir = path_dir + "/"
                  self.mount_paths[path_dir] = True
                elif self.push_file(lib_src_32, new_lib_dst_32, mode='644', file_type=lib_file_type, owner=owner):
                  self.lib32_dst = new_lib_dst_32
                  self.lib32_dir = path_dir + "/"
                  self.mount_paths[path_dir] = True
              self.push_file(Configuration.app_agent_file, new_agent_dex, mode='644', file_type=jar_file_type,
                owner=owner)
              if self.get_file_md5(agent_dex) == self.get_file_md5(new_agent_dex):
                Configuration.app_plugin_home = dex_lib_dir
                # 按次注入命名空间时要用同一套 SELinux 类型/属主覆盖这份内容
                self._agent_dex_mode = '644'
                self._agent_dex_file_type = jar_file_type
                self._agent_dex_owner = owner
                cached_property.reset(self, 'agent_dex', new_agent_dex)
                jar_dir = dex_lib_dir[:-1]
                self.mount_paths[jar_dir] = True

            new_file_md5 = self.get_file_md5(new_app_lib_dst)
            if not new_file_md5:
              self.push_file(abi_lib, new_app_lib_dst, mode='644', file_type=lib_file_type, owner=owner)
              new_file_md5 = self.get_file_md5(new_app_lib_dst)
            if new_file_md5:
              check_file()
            else:
              use_mount = not mount_path_dir.startswith('/data/') and not new_file_md5
              if not use_mount:
                cmds.append('mkdir -p ' + mount_path_dir)
              cp_command = self.copy_script
              # cmds.append('mount -t tmpfs -o size=512M,mode=0755,exec,dev,suid  tmpfs ' + new_lib_dir)
              for i in libs:
                dst_dir = mount_path_dir + i
                if use_mount:
                  tmp_dir = '/data/local/tmp/albatross/' + i + '/'
                  cmds.append(f'rm -rf {tmp_dir} && mkdir -p ' + tmp_dir)
                  staged_agent = None
                  if i == 'lib64':
                    staged_agent = tmp_dir + lib_name
                    cmds.append(f'cp {app_lib_dst} {tmp_dir}')
                    cmds.append(f'chcon  u:object_r:{lib_file_type}:s0 {staged_agent}')
                  elif i == 'lib':
                    if lib_dst_32:
                      staged_agent = tmp_dir + lib_name
                      cmds.append(f'cp {lib_dst_32} {tmp_dir}')
                      cmds.append(f'chcon  u:object_r:{lib_file_type}:s0 {staged_agent}')
                  else:
                    staged_agent = tmp_dir + os.path.basename(agent_dex)
                    cmds.append(f'cp {agent_dex} {tmp_dir}')
                    cmds.append(f'chcon  u:object_r:{jar_file_type}:s0 {staged_agent}')
                  # 把原始目录内容(含 oplus-framework-res.apk 等系统文件)连同各自的 SELinux 上下文复制进暂存目录
                  cmds.append(f'{cp_command} {dst_dir} {tmp_dir[:-1]}')
                  # 只对新加入的 agent 文件设置属主/权限，原始文件保持 copy_with_selinux 复制时的原状
                  if staged_agent:
                    cmds.append(f'chown {owner}:{owner} {staged_agent}')
                    cmds.append(f'chmod 644 {staged_agent}')
                  # bind 不改变 inode 的 SELinux 标签：bind 后该目录沿用它在 /data 下创建时的默认标签
                  # (如 shell_data_file)，zygote 等域对这种类型的目录没有 dir{search} 权限，会读不到目录内的
                  # 框架资源而崩溃。copy_with_selinux 只为目录内的文件/子目录恢复了上下文，遗漏了顶层目录本身，
                  # 这里按原始系统目录的类型(framework→jar_file_type，lib→lib_file_type)补上顶层目录的上下文。
                  dir_file_type = lib_file_type if 'lib' in i else jar_file_type
                  cmds.append(f'chcon u:object_r:{dir_file_type}:s0 {tmp_dir[:-1]}')
                  if use_nsenter:
                    # if 'lib' in i:
                    #   cmds.append(f'chcon -R u:object_r:{lib_file_type}:s0 {tmp_dir}*')
                    # else:
                    #   cmds.append(f'chcon -R u:object_r:{jar_file_type}:s0 {tmp_dir}*')
                    # cmds.append(f'chown -R {owner}:{owner} {tmp_dir}*')
                    # cmds.append(f'chmod -R 644  {tmp_dir}*')
                    cmds.append(f'for daemon in zygote zygote64 adbd; '
                                f'do pids=$(pidof "$daemon") || continue; '
                                f'for z in $pids; '
                                f'do echo "proc:$z"; '
                                f'nsenter --mount=/proc/"$z"/ns/mnt --  /bin/mount --bind {tmp_dir}  {dst_dir}; '
                                f'done; '
                                f'done')
                    cmds.append('wait')
                    if 'lib' in i:
                      cmds.append(f'chcon  u:object_r:{lib_file_type}:s0 {dst_dir}')
                    else:
                      cmds.append(f'chcon  u:object_r:{jar_file_type}:s0 {dst_dir}')
                    # cmds.append('sleep 1')
                  else:
                    # 暂存目录此时已是“原始内容 + agent”的完整副本，直接整体 bind 到目标，
                    # 一步原子替换：替换前 dst 仍是完整的原始系统目录、替换后立刻是完整副本，
                    # 不存在原先“先挂空 tmpfs，再 mv/chmod -R/chcon -R 慢慢填”过程中
                    # zygote fork 读不到 oplus-framework-res.apk 而 ENOENT 致命的空窗。
                    # 权限与 SELinux 上下文已在暂存目录里按文件设好，这里不再对目标做 -R 递归修改
                    # (避免 chmod -R 644 抹掉子目录可进入位、chcon -R 覆盖原始文件标签)。
                    cmds.append(f'mkdir -p {dst_dir}')
                    cmds.append(f'mount --bind {tmp_dir[:-1]} {dst_dir}')
                else:
                  cmds.append('mkdir -p ' + dst_dir)
                  if i == 'lib64':
                    cmds.append(self._atomic_into_dir_cmd(app_lib_dst, dst_dir))
                    cmds.append(f'chcon -R u:object_r:{lib_file_type}:s0 {dst_dir}')
                  elif i == 'lib':
                    if lib_dst_32:
                      cmds.append(self._atomic_into_dir_cmd(lib_dst_32, dst_dir))
                      cmds.append(f'chcon -R u:object_r:{lib_file_type}:s0 {dst_dir}')
                  else:
                    cmds.append(self._atomic_into_dir_cmd(self.agent_dex, dst_dir))
                    cmds.append(f'chcon -R u:object_r:{jar_file_type}:s0 {dst_dir}')
                  cmds.append(f'chown -R {owner}:{owner} {dst_dir}/*')
                  cmds.append(f'chmod 644  {dst_dir}/*')
              # if use_nsenter:
              #   cmds.append(f'chcon  u:object_r:{jar_file_type}:s0 {new_agent_dex}')
              cmds.append('wait')
              cmds.append('echo finish bind')
              shell_command = ' && '.join(cmds)
              script_tmp = tempfile.gettempdir() + '/bind.sh'
              with open(script_tmp, 'w') as fp:
                fp.write(shell_command)
              self.push_file(script_tmp, '/data/local/tmp/script.sh', mode='700')
              res = self.root_shell('/data/local/tmp/script.sh', timeout=120)
              # os.remove(script_tmp)
              time.sleep(1)
              check_file()
      client.set_arch_lib(self.lib_dst)
      if lib_dst_32:
        client.set_2nd_arch_lib(self.lib32_dst)

    if update and self.update_kill:
      self.kill_process(server_dst_basename, 'update lib', reboot_count=5)
      self._invalidate_plugin_env('server (re)started by lib update')
    else:
      client = None
      try:
        client = self.albatross_client_impl(local_port, host, 'albatross-' + device_id, 1500)
        sync_lib()
        # 接管的是"已经在跑的 server"：可能是别的会话/脚本起的、或崩溃后被外部拉起的新进程。
        # 插件环境只存在 server 进程内存里，进程换了缓存就必须失效（同一进程的纯重连不清）。
        self._sync_plugin_env_with_server()
        return client
      except Exception as e:
        if client is not None:
          client.close()
        old_pids = self.kill_process(server_dst_basename, 'connect fail:' + str(e), reboot_count=5)
        if old_pids:
          # 真把旧 server 杀了：环境随进程消失。必须在这里失效 —— 下面的 DeviceReboot
          # 分支会直接抛出，走不到函数尾部"新 server 起来了"那次失效。
          self._invalidate_plugin_env('server killed after connect failure')
          pids = self.pidof(server_dst_basename)
          if pids and old_pids == pids:
            self._cleanup_failed_forward(local_port, 'server restart failure')
            self.reboot('kill albatross server fail')
            raise DeviceReboot(f'device {self.device_id} kill server fail')
    if type(server_port) == str and server_port.startswith('localabstract:'):
      server_port = server_port.split(':')[1]
    if self.shell_user == 'shell':
      # cmd_prefix = "nohup su -c "
      # if sys.platform == 'win32':
      #   cmd = f'{self.shellcmd} "LD_LIBRARY_PATH={lib_dir} {cmd_prefix} \'{server_dst_path} {server_port} >/data/local/tmp/albatross.log 2>&1 &\'"'
      # else:
      #   cmd = f'{self.shellcmd} \'LD_LIBRARY_PATH={lib_dir} {cmd_prefix} "{server_dst_path} {server_port} >/data/local/tmp/albatross.log 2>&1 &"\''
      server_command = f'{server_dst_path} {server_port} >/data/local/tmp/albatross_{self.serial_no}.log 2>&1 &'
      remote_command = f"LD_LIBRARY_PATH={lib_dir} nohup su -c '{server_command}'"
    else:
      cmd_prefix = "nohup "
      cmd = f'{self.shellcmd} "LD_LIBRARY_PATH={lib_dir} {cmd_prefix} {server_dst_path} {server_port} >/data/local/tmp/albatross.log 2>&1 &"'
      remote_command = (
        f'LD_LIBRARY_PATH={lib_dir} nohup {server_dst_path} {server_port} '
        '>/data/local/tmp/albatross.log 2>&1 &')
    # process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=True)
    command = self.shellcmd_list + [remote_command]
    try:
      process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        shell=False, start_new_session=(os.name == 'posix'))
    except BaseException:
      self._cleanup_failed_forward(local_port, 'server process launch failure')
      raise
    client = None
    client_connect_failed = True
    try:
      if self.usb_mode:
        time.sleep(2)
        client = self.albatross_client_impl(local_port, host, 'albatross-' + device_id, 500)
      else:
        client = None
        for i in range(5):
          time.sleep(4)
          try:
            client = self.albatross_client_impl(local_port, host, 'albatross-' + device_id, 500)
            break
          except TimeoutError as e:
            raise
          except OSError as e:
            if str(e) == 'Socket closed':
              continue
            raise
        else:
          client = self.albatross_client_impl(local_port, host, 'albatross-' + device_id, 500)
      client_connect_failed = False
    finally:
      if client_connect_failed:
        if client is not None:
          try:
            client.close()
          except Exception:
            pass
        self._cleanup_failed_forward(local_port, 'client connection failure')
      try:
        if os.name == 'posix':
          os.killpg(process.pid, signal.SIGTERM)
        else:
          process.terminate()
      except (ProcessLookupError, OSError):
        pass
      try:
        process.wait(timeout=5)
      except subprocess.TimeoutExpired:
        try:
          if os.name == 'posix':
            os.killpg(process.pid, signal.SIGKILL)
          else:
            process.kill()
        except (ProcessLookupError, OSError):
          pass
        process.wait()
      finally:
        for stream in (process.stdin, process.stdout, process.stderr):
          if stream is not None:
            stream.close()
    try:
      if self.is_selinux_on():
        client.patch_selinux()
        if self.sdk_version >= 37:
          client.add_selinux_rule('system_server', 'system_server_startup', 'memfd_file', 'execute')
      sync_lib()
      if self.anti_detection:
        self.hide_mount(client)
      self._invalidate_plugin_env('new server started')
      return client
    except BaseException:
      try:
        client.close()
      finally:
        self._cleanup_failed_forward(local_port, 'client initialization failure')
      raise

  def hide_mount(self, client=None):
    if client is None:
      client = self.client
    if 'apd' in self.magisk_install_cmd:
      for p in ['zygote64', 'zygote']:
        carry_on = True
        for pid in self.pidof(p):
          mount_result = client.umount(pid, '/debug_ramdisk/pts:/debug_ramdisk')
          if mount_result != MountResult.MOUNT_SUCCESS:
            carry_on = False
            break
        if not carry_on:
          break
    # if self.support_kpm:
    #   for p in ['ap', 'apd', 'modules', 'service.d']:
    #     client.hide_path('/data/adb/' + p)
    mount_paths = cached_property.get(self, 'mount_paths')
    if mount_paths and len(mount_paths) > 1:
      client.add_launch_umount(':'.join(mount_paths.keys()))

  restart_system_callback = None

  def restart_system_server(self, reason='', sleep_time=1):
    logger.info(f'{self.device_id} try restart system server:' + reason)
    if self.restart_system_callback:
      try:
        self.restart_system_callback(self, reason)
      except:
        pass
    desc = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time()))
    if reason:
      desc = desc + " " + reason
    try:
      self.shell(f'echo "{desc}" >> /data/local/tmp/reboot_system_server_{self.serial_no}')
    except:
      pass
    try:
      self.root_shell('stop')
    except Exception as e:
      # stop 时 adbd 可能被一起带走（部分 ROM 的 stop 会重启 adbd）：命令失败不代表
      # 框架没停，继续把 start 发出去比直接抛出去安全。
      logger.warning('%s root stop failed (adb restarting?): %s', self.device_id, e)
    time.sleep(0.5)
    for attempt in range(3):
      try:
        self.root_shell('start', timeout=10)
        break
      except Exception as e:
        time.sleep(2)
    time.sleep(sleep_time)

  def on_system_subscribe_close(self, client):
    if self.reconnect:
      logger.info('system_server subscriber close')
      try:
        if client.reconnect():
          client.subscribe()
          return
      except:
        pass
    cached_property.delete(self, "system_server_subscriber")
    self._remove_forward_if_unused(getattr(client, 'port', None))

  def on_system_client_close(self, client):
    if self.reconnect:
      logger.info('system_server client close')
      if not client.reconnect():
        cached_property.delete(self, "system_server_client")
        self._remove_forward_if_unused(getattr(client, 'port', None))

  @cached_property
  def brand(self):
    return self.shell('getprop ro.product.brand')

  system_server_address = None

  @cached_property
  def system_server_subscriber(self) -> SystemServerClient:
    port = self.get_forward_port(self.system_server_address)
    if port is None:
      raise RuntimeError(f'failed to allocate system-server forward for {self.device_id}')
    system_client_class = self.system_client_class_impl
    subscribe_client = None
    try:
      subscribe_client = system_client_class(port, '127.0.0.1', 'system-' + self.device_id)
      subscribe_client.add_close_listener(self.on_system_subscribe_close, 'system_subscribe')
      subscribe_client.register_broadcast_handler(subscribe_client.launch_process, self.on_launch_process)
      subscribe_client.subscribe()
      return subscribe_client
    except BaseException:
      if subscribe_client is not None:
        try:
          subscribe_client.close()
        except Exception:
          pass
      self._cleanup_failed_forward(port, 'system subscriber initialization failure')
      raise

  system_client_class_impl = SystemServerClient

  def _system_server_agent_state(self, pid, agent_dst, check_lib=False):
    """返回 (has_agent, stale_agent)。

    system_server 注入的 base lib 可能被复制成随机名（lib<random>.so），
    所以用 agent dex 的映射路径做锚点。已加载的 agent 路径与本次要
    load_dex 的 agent_dst 不一致（例如 Manager 用
    /data/local/tmp/albatross/system_server.dex，CLI 用
    /data/local/tmp/albatross_server.dex）时，把新 agent dex 加载进已有旧
    agent 的进程历史上会让 getDefaultUnixServer 替换 Java RPC 方法表（旧命令
    表索引悬空 → system_server SIGSEGV）；该崩溃链已由 native 侧的二次初始化
    早退修掉，所以“路径不一致/带 (deleted)”现在只是一个**信号**：
    是否真的重启由 agent 版本比较决定（见 check_system_server_update 与
    agent_version.decide_system_server_restart），不再单独构成重启理由——
    版本相同但字节变了的推送会让映射长期处于 (deleted)，那不该反复重启。
    版本门只看 maps 里的映射名，看不到"agent dex 已加载但映射形态异常"的情况。

    check_lib=True 时还要求本次要注入的 lib（self.lib_dst）确实映射在
    目标里且没有被替换过（mapping 不带 ``(deleted)``）。当前生产路径传
    check_lib=False。
    否则 reload 时旧 dex 仍映射、新旧 agent 并存会崩进程。
    """
    if pid <= 0:
      return False, False
    try:
      maps = self.root_shell(f'cat /proc/{pid}/maps') or ''
    except Exception:
      return False, False
    if isinstance(maps, bytes):
      maps = maps.decode('utf-8', 'replace')
    expected_lib = getattr(self, 'lib_dst', None)
    if expected_lib:
      expected_lib = os.path.normpath(str(expected_lib))
    expected_agent = os.path.normpath(str(agent_dst)) if agent_dst else None
    paths = set()
    mapped_deleted = False
    lib_present = False
    lib_deleted = False
    for line in maps.splitlines():
      fields = line.split(maxsplit=5)
      if len(fields) < 6:
        continue
      path = fields[5].strip()
      deleted = path.endswith(' (deleted)')
      if deleted:
        path = path[:-len(' (deleted)')]
      if expected_lib and os.path.normpath(path) == expected_lib:
        lib_present = True
        lib_deleted = lib_deleted or deleted
      # 只认 agent dex 映射：文件映射（.dex/.jar）与内存 dex（[anon:dalvik-... extracted
      # in memory from <源文件>]）两种形态都要算；不能像旧实现那样"maps 里出现 albatross
      # 就算已注入"——system_server 会 mmap 所有已安装 app 的 base.apk，设备上装着
      # qing.albatross / dev.albatross.container 这类包时永远命中 ⇒ 误判成已注入，
      # 于是"agent 文件一变就重启 system_server"（Xiaomi/RedMi 还是整机 reboot，
      # 即使根本没注入过）。agent 也可能是非 albatross 命名的自定义 dst，所以再按
      # 配置的 agent_dst 精确比一次。
      source = mapped_agent_source(path)
      if source is None:
        continue
      normalized = os.path.normpath(source)
      if normalized != expected_agent and not (
          source.lower().endswith(('.dex', '.jar')) and 'albatross' in source.lower()):
        continue
      mapped_deleted = mapped_deleted or deleted
      paths.add(normalized)
    has_agent = bool(paths)
    stale = has_agent and (mapped_deleted or len(paths) > 1
                           or (expected_agent is not None and expected_agent not in paths))
    if check_lib and has_agent and expected_lib:
      stale = stale or not lib_present or lib_deleted
    return has_agent, stale

  def agent_mapping_stale(self, pid) -> bool:
    """目标进程里的 albatross lib/agent dex 是否已被替换（maps 里带 ``(deleted)``）。

    只用于给 ``--reload`` 后的提示（"agent 变了，要换成新 agent 得 --restart"），
    不作闸门：反检测/rwbp 隐藏映射时读不到 maps，读不到一律返回 False，
    不能当成"没变化"的证据。
    """
    if not pid or pid <= 0:
      return False
    try:
      maps = self.root_shell(f'cat /proc/{pid}/maps') or ''
    except Exception:
      return False
    if isinstance(maps, bytes):
      maps = maps.decode('utf-8', 'replace')
    if 'albatross' not in maps.lower():
      return False
    for line in maps.splitlines():
      if 'albatross' in line.lower() and line.rstrip().endswith('(deleted)'):
        return True
    return False

  @cached_property
  def system_server_client(self) -> SystemServerClient:
    """连上 system_server agent；撞上半初始化（端点活着、Java API 没注册）时自愈一次。

    判据/恢复路径见 {@link SystemServerAgentIncomplete}；自愈 = 重启 system_server
    后重试一次，设备侧节流见 {@link try_self_heal_system_server}。
    """
    try:
      return self._init_system_server_client()
    except SystemServerAgentIncomplete as e:
      if not self.try_self_heal_system_server(e):
        raise
      logger.warning('%s system_server agent self-heal restart done; retrying client init',
        self.device_id)
      return self._init_system_server_client()

  def _init_system_server_client(self) -> SystemServerClient:
    client = self.client
    system_client_class = self.system_client_class_impl
    agent_dst = Configuration.system_server_agent_dst
    if self.is_selinux_on():
      client.patch_selinux()
    self.check_system_server_update(client)
    server_pid = self.system_server_pid(client)
    if server_pid <= 0:
      self.restart_system_server('system server dead', sleep_time=16)
      server_pid = self.system_server_pid(client)
    if server_pid <= 0:
      return cached_property.nil_value
    res = client.inject_albatross(server_pid, system_client_class.inject_flags, '')
    if res < 0:
      return cached_property.nil_value
    # unix_address = Configuration.system_server_listen_address
    res = client.load_dex(server_pid, agent_dst, None, Configuration.albatross_class_name,
      Configuration.system_server_init_class, Configuration.albatross_register_func,
      system_client_class.albatross_init_flags, None, self.system_server_init_flags, timeout=30)
    if res == DexLoadResult.DEX_HALF_INIT:
      # 端点活着、Java 表空：**这个进程已经用掉了唯一一次初始化机会**，重试只会继续
      # 拿到 11，唯一恢复是重启 system_server。抛给自愈路径（重启一次后重试）。
      raise SystemServerAgentIncomplete(
        'system_server agent is half-initialized (load_dex reported DEX_HALF_INIT): the native '
        'endpoint is up but the Java RPC table was never registered (the first load_dex in this '
        'process failed after createServer, so every later attempt is refused); only a restart '
        'can recover. Fix the first failure first (agent dex vs native lib, framework namespace); '
        'see the device log for SystemServerInjectAgent.loadLibrary')
    if res in [DexLoadResult.DEX_LOAD_SUCCESS, DexLoadResult.DEX_ALREADY_LOAD]:
      system_server_address = client.get_address(server_pid)
      system_server_address = 'localabstract:' + system_server_address
      self.system_server_address = system_server_address
      port = self.get_forward_port(system_server_address)
      if port is None:
        raise RuntimeError(f'failed to allocate system-server forward for {self.device_id}')
      system_server = self._connect_system_server_client(port)
      if self.auto_subscribe_system_server:
        subscribe_client = None
        try:
          subscribe_client = system_client_class(port, '127.0.0.1', 'system-' + self.device_id)
          subscribe_client.register_broadcast_handler(subscribe_client.launch_process, self.on_launch_process)
          subscribe_client.subscribe()
          subscribe_client.add_close_listener(self.on_system_subscribe_close, 'system_subscribe_close')
          # system_server.set_intercept_app(None)
          cached_property.reset(self, 'system_server_subscriber', subscribe_client)
        except BaseException:
          logger.exception(f'device {self.device_id} get system server subscriber fail')
      system_server.add_close_listener(self.on_system_client_close, 'system_disconnect')
      if res == DexLoadResult.DEX_LOAD_SUCCESS:
        system_inject_callback = self.system_inject_callback
        if system_inject_callback:
          try:
            system_inject_callback(self, system_server)
          except:
            pass
      return system_server
    # 其它非成功码（DEX_CLASS_NO_FIND/DEX_INIT_FAIL/...）以前是静默返回 nil，日志里只剩
    # "system client init failed"。把真实码打出来，才能区分"类找不到(命名空间不配套)"
    # 和"Java init 失败"。
    logger.warning('%s load_dex(system agent, pid=%s) -> %s',
      self.device_id, server_pid, result_name(res))
    return cached_property.nil_value

  def _connect_system_server_client(self, port) -> SystemServerClient:
    """建 SystemServerClient 并校验 Java 侧 API 真的注册了。

    只"能连上端点"不够：半初始化的 agent 端点活着，但 RPC 表只有 native/基础方法
    （实测 36 个，没有 init/get_version）。旧实现直接 `system_server.init()`，在那种
    进程上抛的是一句 `AttributeError: SystemServerClient has no rpc api or broadcast:
    init`，到上层只剩 "system client initialization failure"，看不出根因。这里显式
    判出来交给自愈路径，其它异常也把真实 message 打出来。
    """
    system_client_class = self.system_client_class_impl
    system_server = None
    try:
      system_server = system_client_class(port, '127.0.0.1', 'system-' + self.device_id)
      apis = system_server.allow_apis or {}
      if 'init' not in apis:
        raise SystemServerAgentIncomplete(
          f'system_server agent endpoint is up but its Java API is not registered '
          f'({len(apis)} base methods, no init rpc); the agent is half-initialized and '
          f'load_dex keeps refusing re-init')
      if not system_server.init():
        raise SystemServerAgentIncomplete(
          'system_server agent init() returned false (system hooks not installed)')
      return system_server
    except BaseException as e:
      if system_server is not None:
        try:
          system_server.close()
        except Exception:
          pass
      self._cleanup_failed_forward(port, 'system client initialization failure')
      if not isinstance(e, SystemServerAgentIncomplete):
        logger.warning('%s system_server client init failed: %s', self.device_id, e)
      raise

  # 半初始化 agent 的自愈：同一设备 N 秒内只重启一次（坏 ROM 上避免每轮任务都重启）；
  # ALBATROSS_NO_SS_SELFHEAL=1 关闭（只报错不自愈）。
  system_server_selfheal_interval = 600
  system_server_selfheal_enabled = not _env_bool('ALBATROSS_NO_SS_SELFHEAL', False)

  connect_callback = None
  system_inject_callback = None

  @cached_property
  def client(self):
    client = self.get_client()
    client.add_close_listener(self.__on_close, 'albatross server api')
    if self.connect_callback is not None:
      try:
        self.__dict__['client'] = client
        self.connect_callback(self, client)
      except:
        pass
    return client

  def clear_plugins(self):
    assert self.init_plugin_env
    return self.client.clear_plugins()

  @cached_property
  def is_64(self):
    return '64' in self.cpu_abi

  @cached_property
  def abi_lib_name(self):
    return Configuration.abi_lib_names[self.cpu_abi]

  @cached_property
  def cpu_abi(self):
    cpu_abi = self.shell('getprop ro.product.cpu.abi')
    if cpu_abi and cpu_abi in ['arm64-v8a', 'armeabi-v7a', 'x86_64', 'x86']:
      return cpu_abi
    file_type = self.shell('file /system/bin/sh')
    if 'arm64' in file_type:
      return 'arm64-v8a'
    if 'arm' in file_type:
      return 'armeabi-v7a'
    if 'x86' in file_type:
      if '64' in file_type:
        return 'x86_64'
      return 'x86'
    return cached_property.nil_value

  app_inject_flags = InjectFlag.KEEP | InjectFlag.UNIX
  app_init_flags = AlbatrossInitFlags.FLAG_LOG | AlbatrossInitFlags.FLAG_CALL_CHAIN | AlbatrossInitFlags.FLAG_INIT_RPC

  def add_init_flags(self, flag: AlbatrossInitFlags):
    self.app_init_flags = self.app_init_flags | flag

  def add_inject_flags(self, flag: InjectFlag):
    old_flags = self.app_inject_flags
    app_inject_flags = old_flags | flag
    if old_flags != app_inject_flags:
      self.app_inject_flags = app_inject_flags
      client: AlbatrossClient = cached_property.get(self, 'client')
      if client:
        client.set_inject_flags(app_inject_flags, self.temp_path)

  def on_launch_process(self, uid: int, pid: int, pkg: str, process: str, process_info: dict) -> byte:
    logger.info(f'launch process {uid}:{pid}:{process} {process_info}')
    inject_record = self.process_launch_callback.get(uid)
    if inject_record:
      count = self.app_launch_count[uid]
      self.app_launch_count[uid] = count + 1
      if count < self.max_launch_count:
        plugin_dex, plugin_lib, plugin_class, arg_str, arg_int, namespace = inject_record
        self.attach(pid, plugin_dex, plugin_class, plugin_lib, arg_str, arg_int,
          self.app_init_flags | AlbatrossInitFlags.FLAG_INJECT, namespace=namespace)
      else:
        return -1
    return 1

  def bind_arm_script(self, uid, client):
    """把 uid 的共享武装脚本绑到 client（与根服务客户端 AlbatrossClient.arm_scripts
    同一份列表）。绑定后 client 重连（reconnect）时会自动重放脚本；要立即恢复
    现场用返回值里的列表调 client.replay_arm()。"""
    return self.client.bind_arm_script(uid, client)

  def replay_arm_scripts(self, uid, client):
    """绑定并立即在 client 上重放 uid 的武装脚本（launch 重启后恢复 cmodule/
    hook/trace 现场）。单条失败不中断，返回 [(method, result, exception)]。"""
    script = self.bind_arm_script(uid, client)
    return client.replay_arm(script) if script else []

  def _apply_launch_filter(self, server_client, uid, pkg, processes,
      component_types: ComponentTypes = None):
    """把 (进程名, 组件类型) 过滤下到 system_server agent。

    旧 agent 没有 set_intercept_filter 时明确报错——绝不静默退回「按 uid 全量注入」。
    """
    try:
      processes, component_types = normalize_launch_filter(processes, component_types)
    except ValueError as exc:
      raise PluginInjectionError(f'invalid launch filter: {exc}') from exc
    if not has_launch_filter(processes, component_types):
      return
    try:
      ok = server_client.set_intercept_filter(uid, pkg, processes, component_types)
    except Exception as exc:
      raise PluginInjectionError(
        'the deployed system_server agent does not support launch filters '
        '(set_intercept_filter missing); refresh resource/ and let the new agent take effect: '
        f'{exc}') from exc
    if not ok:
      raise PluginInjectionError(
        f'system_server rejected the launch filter (processes={processes!r}, '
        f'component_types={component_types!r})')

  def launch(self, target_package, plugin_dex=None, plugin_class=None, plugin_lib=None, plugin_params: str = None,
      plugin_flags: int = 0, activity: str = None, *, processes=None,
      component_types: ComponentTypes = None,
      rebuild=False, use_cache=True, namespace=None):
    """冷启动并注入；plugin_dex/plugin_class 为 None 时只注入 app_agent(AppApi 的 RPC 可用)。

    activity 为空时先让 system_server 用 getLaunchIntentForPackage 找 front-door；
    找不到（部分 ROM/app 的 MAIN+LAUNCHER 解析不出来）再用 dumpsys/cmd 解析出的
    main activity 显式启动。

    processes / component_types 是 launch 二级过滤（语法见 albatross.launch_filter）：
    例如 processes="main" 只注入主进程；component_types 优先用 ComponentType 枚举
    （``[ComponentType.ACTIVITY, ComponentType.SERVICE.exclude()]``），字符串写法也兼容。
    """
    if plugin_dex is None and (plugin_class or plugin_lib):
      raise ValueError('plugin_class/plugin_lib require plugin_dex (pass none of them for agent-only launch)')
    if not self.is_app_install(target_package):
      raise PackageNotInstalled(target_package)
    plugin_dex, plugin_class, _ = _prepare_plugin_arg(
      plugin_dex, plugin_class, rebuild=rebuild, use_cache=use_cache)
    launch_callback = self.process_launch_callback
    clear_history_launch = Configuration.clear_history_launch
    if clear_history_launch:
      launch_callback.clear()
    server_client = self.system_server_client
    assert server_client.init_intercept() != 0
    server_client.force_stop_app(target_package)
    app_id = server_client.set_intercept_app(target_package, clear_history_launch)
    if app_id > 0:
      self._apply_launch_filter(server_client, app_id, target_package, processes, component_types)
    assert self.system_server_subscriber
    launch_callback[app_id] = (plugin_dex, plugin_lib, plugin_class, plugin_params, plugin_flags,
    namespace)
    self.app_launch_count[app_id] = 0
    result = server_client.start_activity(target_package, activity, 0)
    if activity is None and isinstance(result, str) and result.startswith('Unable to find a front-door activity'):
      component = self.get_app_main_activity(target_package)
      if component and '/' in component:
        _, activity = component.partition('/')
        if activity.startswith('.'):
          activity = target_package + activity
        result = server_client.start_activity(target_package, activity, 0)
    if result not in (None, '', 'success'):
      raise RuntimeError(f'failed to start {target_package}: {result}')

  def create_dex_oat_dir(self, dex_path):
    dex_dir = os.path.dirname(dex_path)
    oat_dir = dex_dir + '/oat/' + self.abi_lib_name
    self.root_shell('mkdir -p ' + oat_dir + " && chmod 777 " + oat_dir)

  system_server_init_flags = 3
  system_server_restart_callback = None
  temp_path = 'jit-cache'
  # ALBATROSS_SYSTEM_AGENT_RESTART=always 退回"有变化/映射脏就重启"的旧行为（改 agent
  # 忘记 bump 版本号时用）；默认 version = 只按 agent 版本比较决定是否重启。
  system_server_restart_policy = restart_policy_from_env()
  _system_server_restart_marker = None
  _system_server_agent_version_cache = None

  def system_server_agent_version(self):
    """本地 payload（Configuration.system_server_agent_file）里的 agent 版本。

    无版本信息（老构建/非本仓产物/文件读不到）返回 None，调用方退回旧判据。
    按 path+mtime+size 缓存，同一进程内重复调用不重复读盘。P4 载荷读的是
    host 侧重写后的 dex（方法名变了，版本 tag 字符串保留）。
    """
    try:
      path = (framework_dex_for(Configuration.system_server_agent_file)
              if Configuration.native_methods
              else Configuration.system_server_agent_file)
    except (PluginInjectionError, OSError, ValueError):
      return None
    try:
      stat = os.stat(path)
      key = (path, stat.st_mtime_ns, stat.st_size)
    except (OSError, TypeError):
      return None
    cached = self._system_server_agent_version_cache
    if cached is not None and cached[0] == key:
      return cached[1]
    version = read_agent_version(path, prefix=Configuration.agent_version_prefix)
    self._system_server_agent_version_cache = (key, version)
    return version

  def _probe_system_server_agent_version(self, client, pid, timeout=8):
    """问**正在运行**的 system_server agent 自报版本（RPC get_version）。

    不能靠 maps/文件内容推断：agent 是从注入那一刻的 dex 加载的，之后设备上的文件
    被覆盖（哪怕同版本）都看不出来，而"是否需要重启"正是要判断这件事。

    返回 ``(version, has_version_rpc)``，三种结果：
    - ``(N, True)``：探针拿到运行版本。
    - ``(None, False)``：连上了，但 RPC 表里没有 get_version——老 agent（版本门控
      之前的构建）。这是**确定的**"比任何带版本的部署都旧"，调用方可以据此重启。
    - ``(None, True)``：其余失败（连接断开、超时、RPC 报错、forward 失败、pid<=0、
      映射被隐藏等）：只是**探针失败**（agent 忙/抖动），调用方按"版本未知"退回旧
      判据——不能把探针失败当成"必须重启"。
    """
    if pid <= 0:
      return None, True
    port = None
    probe = None
    try:
      address = client.get_address(pid)
      if not address:
        return None, True
      port = self.get_forward_port('localabstract:' + str(address))
      if port is None:
        return None, True
      probe = self.system_client_class_impl(port, '127.0.0.1', 'system-probe-' + self.device_id,
        timeout=timeout)
      apis = probe.allow_apis or {}
      if 'get_version' not in apis:
        logger.info('%s running system_server agent has no get_version rpc (%d methods): '
                    'it predates the version gate', self.device_id, len(apis))
        return None, False
      return int(probe.get_version()), True
    except Exception as e:
      logger.info(f'{self.device_id} probe system_server agent version failed: {e}')
      return None, True
    finally:
      if probe is not None:
        try:
          probe.close()
        except Exception:
          pass
      if port is not None:
        try:
          self._remove_forward_if_unused(port, timeout=2)
        except Exception:
          pass

  def system_server_pid(self, client=None) -> int:
    """取 system_server pid：**优先 adb shell**，RPC 只作兜底。

    `restart_system_server` 的 `stop`/`start` 在部分设备上会连带重启 adbd：根服务的
    adb forward 和 RPC socket 一起断，`client.get_process_pid` 在重启窗口里恒失败。
    `self.shell` 每次新起 adb 连接（adb client 自己会重连），是"重启后等进程换掉"
    这条路径唯一可靠的取 pid 方式。返回 0 = 取不到。
    """
    try:
      out = self.shell('pidof system_server') or ''
      for token in str(out).split():
        if token.isdigit():
          return int(token)
    except Exception:
      pass
    if client is not None:
      try:
        pid = client.get_process_pid('system_server')
        if pid > 0:
          return pid
      except Exception:
        pass
    return 0

  def wait_system_server_pid_change(self, client, old_pid, timeout=90):
    """等 system_server 真的换进程；返回新 pid，超时返回 None。

    `restart_system_server` 的 stop/start 是异步的（`stop` 只是让 init 去杀），慢设备/
    慢模拟器上固定 sleep 20s 之后旧 pid 可能还没退（或新 pid 还没起来）：此时后面的
    `check_system_server_update` 会读到"旧 pid + 旧 agent"，误判成还要重启；
    `system_server_client` 也会拿旧 pid 去 inject。这里只在 pid 没变时额外等，正常路径
    的耗时不变。

    pid 走 {@link system_server_pid}（adb shell 优先）：重启可能连带 adbd 重启，
    RPC 通道在这段时间里是断的，不能用它判断"pid 没变"。
    """
    if old_pid <= 0:
      return None
    deadline = time.time() + timeout
    while time.time() < deadline:
      pid = self.system_server_pid(client)
      if 0 < pid != old_pid:
        return pid
      time.sleep(1)
    return None

  def wait_system_server_ready(self, client, pid=None, timeout=60):
    """等 system_server 真正可注入：ActivityManager 已注册并能应答。

    11-11 的现场（RHX/PHB110 类 A16 机）就是 restart 后固定 sleep 20s 立刻
    inject+load_dex：`SystemServerInjectAgent.init()` 失败 ⇒ native 侧
    `server->userData` 已置上、Java API 没注册 ⇒ 之后永久 refuse-re-init。
    探针用 `service check activity` + `am get-current-user`（两者都过 = AMS 能应答），
    比固定 sleep 稳；pid 不匹配（又换进程了）也按未就绪重试。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
      cur = self.system_server_pid(client)
      if cur > 0 and (pid is None or cur == pid):
        try:
          if 'found' in (self.shell('service check activity') or ''):
            if (self.shell('am get-current-user') or '').strip().isdigit():
              return True
        except Exception:
          pass
      time.sleep(1)
    return False

  def _system_server_agent_endpoint_present(self, client, pid) -> bool:
    """agent 的 native 证据：根服务能 reattach 出它的 unix 端点。

    system_server 的 maps 里看不到 agent 是设计使然（内存 dex/零 loader + 随机库名
    lib<rand>.so），`_system_server_agent_state` 只看 dex 映射会漏判。端点能
    reattach 说明进程里确实有 agent（get_address 内部会 attachExistingInjectInstance）。
    """
    try:
      return bool(client.get_address(pid))
    except Exception:
      return False

  def _system_server_agent_detected(self, client, pid, agent_dst):
    """maps 判据 + native 端点证据，合成 (has_agent, stale_agent)。

    maps 里探不到 agent 是设计使然（内存 dex/零 loader + 随机库名 lib<rand>.so）：
    端点能 reattach 就说明进程里确实有 agent。补上这条证据，否则版本门永远判
    "no agent injected yet"、旧 agent 再也换不掉（6d9ad3ef 的半初始化事故）。
    """
    has_agent, stale = self._system_server_agent_state(pid, agent_dst, check_lib=False)
    if not has_agent and self._system_server_agent_endpoint_present(client, pid):
      has_agent = True
    return has_agent, stale

  def _system_server_selfheal_guard_path(self) -> str:
    try:
      serial = getattr(self, 'serial_no', None) or self.device_id
    except Exception:
      serial = self.device_id
    safe = re.sub(r'[^0-9A-Za-z_.-]', '_', str(serial))
    return f'/data/local/tmp/albatross_ss_selfheal_{safe}'

  def _system_server_selfheal_last_at(self) -> int:
    try:
      out = self.shell(f'cat {self._system_server_selfheal_guard_path()} 2>/dev/null') or ''
      for line in reversed(out.strip().splitlines()):
        if line.strip().isdigit():
          return int(line.strip())
    except Exception:
      pass
    return 0

  def _record_system_server_selfheal(self, when):
    try:
      self.root_shell(f'echo {int(when)} > {self._system_server_selfheal_guard_path()}')
    except Exception:
      pass

  def try_self_heal_system_server(self, reason) -> bool:
    """半初始化 agent 的自愈：重启 system_server 一次，让新 agent 干净加载。

    背景是 system_server agent 的半初始化缺陷：
    `SystemServerInjectAgent.loadLibrary` 先 createServer（native 侧即置上"已初始化"）
    再 init；init 失败后进程只能靠重启恢复，而版本门看不到这种 agent（maps 里没有
    dex 映射）。这里按"端点活着 + Java API 没注册"判出来，重启一次再重试。
    设备侧节流（`system_server_selfheal_interval`）防止坏 ROM 上每轮任务都重启。
    """
    if not self.system_server_selfheal_enabled:
      logger.error('%s system_server agent unusable (%s); auto self-heal disabled '
                   '(ALBATROSS_NO_SS_SELFHEAL)', self.device_id, reason)
      return False
    now = time.time()
    last = self._system_server_selfheal_last_at()
    if last and now - last < self.system_server_selfheal_interval:
      logger.error('%s system_server agent unusable (%s); auto self-heal skipped: '
                   'system_server was restarted %ds ago (interval %ds)',
        self.device_id, reason, int(now - last), self.system_server_selfheal_interval)
      return False
    client = self.client
    old_pid = self.system_server_pid(client)
    logger.warning('%s system_server agent unusable (%s); restarting system_server to reload '
                   'the agent (old pid=%s)', self.device_id, reason, old_pid or 'unknown')
    self._record_system_server_selfheal(now)
    self.restart_system_server(f'system_server agent self-heal: {reason}', 0)
    if old_pid > 0:
      # 旧进程在的话必须看到它真的换掉：pid 没变就注入 = 往一个正在退出的
      # system_server 里 load_dex，正是半初始化的来源。
      new_pid = self.wait_system_server_pid_change(client, old_pid, timeout=90)
      if new_pid is None:
        logger.error('%s system_server pid did not change after self-heal restart (old=%s)',
          self.device_id, old_pid)
        return False
    else:
      new_pid = self.system_server_pid(client)
    if new_pid is None or new_pid <= 0:
      logger.error('%s system_server pid not found after self-heal restart (old=%s)',
        self.device_id, old_pid)
      return False
    if not self.wait_system_server_ready(client, new_pid, timeout=60):
      logger.error('%s system_server (pid=%s) not ready after self-heal restart',
        self.device_id, new_pid)
      return False
    # 重启可能把 adbd 一起带走：先重连根服务通道（forward 可能已失效），失败就丢掉
    # 缓存的 client，让下一次访问重新准备/拉起 server——否则后面的 inject 会打在
    # 一个已断的 socket 上。
    try:
      if not client.reconnect():
        c = self.get_client()
        c.close()
        client.port = c.port
        client.reconnect()
    except Exception:
      cached_property.delete(self, 'client')
    old_subscriber = cached_property.pop(self, 'system_server_subscriber')
    if old_subscriber is not cached_property.nil_value and old_subscriber is not None:
      try:
        old_subscriber.close()
      except Exception:
        pass
    return True

  def check_system_server_update(self, client):
    """按 agent 版本决定是否为新的 system_server agent 重启 system_server。

    判据见 agent_version.decide_system_server_restart：只有"运行中的 agent 版本
    < 即将部署的版本"才重启。探不到运行版本（agent 忙/RPC 超时）不等于要重启——
    退回"文件更新/映射脏"的旧判据；唯一例外是运行中的 agent 连 get_version RPC
    都没有（确定早于版本门控的老构建），此时允许重启。版本相同（字节变了：注释/
    日志/内部重构）只推文件，不重启——旧行为是 push_file 一发现内容变化就软重启
    （Xiaomi/RedMi 还是整机 reboot），等于 agent 有任何改动都会断一次系统服务。
    """
    agent_dst = Configuration.system_server_agent_dst
    # P4 载荷：客户端固定 host 侧先重写方法名（新 server 已支持设备端 P4，但没有
    # 能力探测；旧 server 会静默不改）；没有 P4 元数据时直接推原路径（零改动）。
    local_dex = (framework_dex_for(Configuration.system_server_agent_file)
                 if Configuration.native_methods
                 else Configuration.system_server_agent_file)
    status = self.push_file_ex(local_dex, agent_dst, mode='444',
      file_type=self.file_type)
    if status == PushStatus.UPDATED:
      self.create_dex_oat_dir(agent_dst)
    if not self.update_kill_system_server:
      if status == PushStatus.UPDATED:
        logger.info('system_server agent updated on device but restart is disabled '
                    '(NOT_UPDATE_SYSTEM_SERVER set): the running agent stays on the old build')
      return
    if status == PushStatus.FAILED:
      # 设备上的文件可能是任意旧版本：此时拿本地版本去比会每轮都判"要重启"，
      # 而重启后加载的还是那份旧文件 —— 重启风暴。
      logger.error('system_server agent push failed; skip the restart decision '
                   '(the deployed agent may be stale)')
      return
    server_pid = self.system_server_pid(client)
    if server_pid <= 0:
      return
    has_agent, stale_agent = self._system_server_agent_detected(client, server_pid, agent_dst)
    deployed = self.system_server_agent_version()
    running, running_has_version_rpc = None, True
    if has_agent and deployed is not None:
      running, running_has_version_rpc = self._probe_system_server_agent_version(client,
        server_pid)
    restart, reason = decide_system_server_restart(has_agent=has_agent, running=running,
      deployed=deployed, file_updated=status == PushStatus.UPDATED, mapping_stale=stale_agent,
      running_has_version_rpc=running_has_version_rpc,
      policy=self.system_server_restart_policy)
    # 运行版本未知的两种形态分开显示：探针失败（unknown）vs 老 agent 没有 get_version。
    running_text = 'unknown' if running is None else 'v%d' % running
    if running is None and not running_has_version_rpc:
      running_text = 'unknown (no get_version rpc)'
    if not restart:
      if has_agent:
        logger.debug('system_server agent: keep (running=%s, deployed=%s): %s',
          running_text, 'unknown' if deployed is None else 'v%d' % deployed, reason)
      return
    marker = (running, deployed)
    if marker == self._system_server_restart_marker:
      logger.error('system_server agent: still not up to date after an earlier restart in this '
                   'session (running=%s, deployed=%s); refusing to restart again. '
                   'Check that %s is the dex actually being loaded.',
        running_text, 'unknown' if deployed is None else 'v%d' % deployed, agent_dst)
      return
    self._system_server_restart_marker = marker
    logger.info('system_server agent: restart (running=%s, deployed=%s): %s',
      running_text, 'unknown' if deployed is None else 'v%d' % deployed, reason)
    if self.brand in [DeviceBrand.RedMi, DeviceBrand.Xiaomi]:
      self.reboot('system server agent update', 40)
      raise DeviceReboot(f'reboot device {self.device_id}')
    else:
      self.restart_system_server('system server agent update:' + reason, 20)
    # client可能已经断连了。stop/start 是异步的：必须等 system_server 真换进程、
    # 且 AMS 能应答后再让后面的 inject+load_dex 进场，否则 init 失败会留下
    # "端点活着、Java API 没注册"的半初始化 agent（只能再重启才能恢复）。
    new_pid = self.wait_system_server_pid_change(client, server_pid, timeout=90)
    if new_pid is None:
      logger.warning('system_server pid did not change within 90s after restart (old pid=%s)',
        server_pid)
    elif not self.wait_system_server_ready(client, new_pid, timeout=60):
      logger.warning('system_server (pid=%s) not ready after restart; the next injection may '
                     'hit a half-booted system_server', new_pid)
    if self.brand in [DeviceBrand.RealMe, DeviceBrand.OnePlus, DeviceBrand.OPPO]:
      time.sleep(20)
      try:
        if self.usb_mode:
          self.back()
      except Exception:
        # adbd 可能还在重启，按键失败不影响后面的 reconnect/inject
        pass
    system_server_restart_callback = self.system_server_restart_callback
    try:
      if not client.reconnect():
        c = self.get_client()
        c.close()
        client.port = c.port
        client.reconnect()
    except Exception:
      # 有的设备 stop/start 会连带重启 adbd：forward/socket 全断，重连必然失败。
      # 丢掉缓存的 client，下一次访问会重新准备/拉起 server —— 不要让"重启成功、
      # 只是通道断了"变成整轮任务失败。
      logger.warning('%s reconnect after system_server restart failed '
                     '(adb may have restarted); reset client cache', self.device_id)
      cached_property.delete(self, 'client')
    finally:
      if system_server_restart_callback is not None:
        system_server_restart_callback(self)

  # init_plugin_env 缓存归属的 root server 进程 pid（None = 还没成功配置过/已失效）。
  # 插件环境全部写在 server 进程内存里（src/server 的 setSystemServerAgent/setAppAgent
  # 改的是静态变量），所以"配好了"只对那一个进程成立，进程换了缓存必须作废。
  _plugin_env_server_pids = None

  def _current_server_pids(self):
    """当前 root server 的进程 pid 集合；读不到返回 None（当作"确认不了"）。"""
    try:
      return tuple(self.pidof(os.path.basename(Configuration.server_dst_path)))
    except Exception:
      return None

  def _invalidate_plugin_env(self, reason=None):
    """丢掉 init_plugin_env 缓存：当前 server 不再是配过环境的那一个。

    server 换进程（别的会话/脚本重启、崩溃后被外部拉起、被我们 kill）或设备重启后，
    server 内存里的插件环境（system_server agent 路径/类名、app agent、inject flags、
    SELinux 补丁）随之消失；缓存若还是 True，`if not self.init_plugin_env` 与
    `assert self.init_plugin_env` 会放行一个空环境，表现为插件加载失败/静默走错路径。
    """
    had_cache = 'init_plugin_env' in self.__dict__
    cached_property.delete(self, 'init_plugin_env')
    self._plugin_env_server_pids = None
    if had_cache and reason:
      logger.info(f'{self.device_id} invalidate cached plugin env: {reason}')
    return had_cache

  def _sync_plugin_env_with_server(self, reason='take over running server'):
    """接管既有 server 后校验环境缓存归属：server 进程换了才失效。

    判据只看 server 进程 pid —— 同一进程上的纯重连（adb forward 断开/网络抖动）不清，
    否则每次重连都会把整套环境重放一遍；pid 读不到（确认不了）时按失效处理，因为
    重放环境是幂等的，而漏放会把空环境当成配好的。
    """
    if 'init_plugin_env' not in self.__dict__:
      return False
    known = self._plugin_env_server_pids
    current = self._current_server_pids()
    if known is not None and current is not None and current == known:
      return False
    return self._invalidate_plugin_env(
      f'{reason}: server instance changed {known} -> {current}')

  def _system_agent_block_reason(self, live_namespace):
    """运行中 system_server 与本地载荷命名空间不一致时的告警文本；None = 可以更新。

    根服务现在从 system dex 自己的 namespace 派生注入用的 core 类
    （`alb_server_core_class_for_dex`），不再借 `set_app_agent` 的
    `albatross_class_name`；但**覆盖 system agent 仍会换掉设备上的 agent dex**：
    Manager 装的改名核心配的是改名/obf 的原生库，塞一份 canonical dex 进去，
    下一次 system_server 重启就会 dex 与 lib 不配套（agent 半死 → `DEX_SEND_ERR`）。
    所以活体命名空间与本客户端载荷不一致时拒绝覆盖并告警。
    """
    if not live_namespace:
      return None
    if os.environ.get('ALBATROSS_SYSTEM_AGENT_OVERWRITE') == '1':
      return None
    from .injection_namespace import payload_namespace
    payload = payload_namespace()
    if live_namespace == payload:
      return None
    return (
      f'system_server is running framework namespace {live_namespace!r} but this client '
      f'payload is {payload!r} (resource_dir={Configuration.resource_dir}); not overwriting '
      'its system agent — the running deployment may be from another client (Manager/core). '
      'Point resource_dir at the matching payload, or set ALBATROSS_SYSTEM_AGENT_OVERWRITE=1 '
      'to force the canonical deployment (takes effect after the next system_server restart).')

  default_live_namespace = True

  @cached_property
  def init_plugin_env(self):
    try:
      client = self.client
      # 先记下正在配置的是哪个 server 进程：RPC 都成功才认（失败时不留缓存/不记归属）
      server_pids = self._current_server_pids()
      agent_dst = Configuration.system_server_agent_dst
      # 探测失败（老 agent / 没注入 / 自定义 Device 子类没实现）不能拖垮环境初始化：
      # 未知就按旧行为走设备记录。
      try:
        live_namespace = self.system_server_namespace()
      except Exception:
        live_namespace = None
      block_reason = self._system_agent_block_reason(live_namespace)
      if block_reason:
        logger.error('init plugin env: ' + block_reason)
      else:
        self.check_system_server_update(client)
        client.set_system_server_agent(agent_dst, Configuration.system_server_init_class, "system_server",
          AlbatrossInitFlags.NONE, None, self.system_server_init_flags)
      # app agent 是进程级单例：默认值跟运行中的 system_server 命名空间一致（两者
      # 共用设备上的同一份 arch lib，命名空间必须配套），查不到再退回设备记录
      # （B 档按次注入的语义：launch 路径沿用上一次注入用的命名空间）。
      if self.default_live_namespace:
        plan = injection_namespace_plan(live_namespace or self.current_agent_namespace())
      else:
        plan = injection_namespace_plan(self.current_agent_namespace() or live_namespace)
      agent_dex = self.agent_dex_for(plan.namespace)
      client.set_app_agent(agent_dex, None, plan.albatross_class_name,
        plan.agent_class, Configuration.albatross_register_func, self.app_init_flags)
      if self.app_inject_flags != InjectFlag.KEEP | InjectFlag.UNIX:
        client.set_inject_flags(self.app_inject_flags, self.temp_path)
      if not client.patch_selinux():
        self.setenforce(False)
      self._plugin_env_server_pids = server_pids
      return True
    except Exception as e:
      logger.error('init plugin env fail:' + str(e))
      return cached_property.nil_value

  def launch_fast(self, target_package, plugin_dex, plugin_class=None, plugin_params: str = None,
      plugin_flags: int = 0, plugin_lib=None, raise_on_fail=False, *, processes=None,
      component_types: ComponentTypes = None,
      rebuild=False, use_cache=True, namespace=None):
    if plugin_dex is None:
      raise ValueError('launch_fast 需要插件规则;只注入 app_agent 用 launch(pkg) 或 start_app + attach(pkg)')
    uid = self.get_package_uid(target_package)
    if not uid:
      failures = [no_process_failure(target_package, uid)]
      report_attach_failures('launch_fast', target_package, failures, 0, raise_on_fail)
      return False
    try:
      processes, component_types = normalize_launch_filter(processes, component_types)
    except ValueError as exc:
      failures = [attach_failure('launch_filter', detail=str(exc),
        hint='--processes/--component-types 规格不合法（逗号分隔，token 不能为空/不能有非法字符）')]
      report_attach_failures('launch_fast', target_package, failures, 0, raise_on_fail)
      return False
    if not self.init_plugin_env:
      failures = [attach_failure('init_plugin_env', detail=f'{target_package}: 插件环境初始化失败',
        hint='看上面 init plugin env fail 的 error 日志(dex/agent 推送、device config、selinux 等)')]
      report_attach_failures('launch_fast', target_package, failures, 0, raise_on_fail)
      return False
    plan = injection_namespace_plan(namespace or self.current_agent_namespace())
    if plan.renamed:
      # launch 注入走 root server 的 set_app_agent 默认值：换命名空间后必须重下发，
      # 否则冷启动进程里加载的 agent 与插件 dex 的类名对不上。
      self.configure_app_agent(plan.namespace)
    client = self.client
    plugin = self.register_plugin(plugin_dex, plugin_class, plugin_params, plugin_flags, plugin_lib,
      rebuild=rebuild, use_cache=use_cache, namespace=plan.namespace)
    process_arg = target_package if uid == SYSTEM_UID else None
    try:
      res = _add_plugin_rule(client, plugin.plugin_id, uid, process_arg, target_package,
        processes, component_types)
    except PluginInjectionError as exc:
      failures = [attach_failure('add_plugin_rule_ex', detail=f'{target_package}: {exc}',
        hint='根服务不支持 add_plugin_rule_ex（launch 过滤）：先更新 albatross_server/核心包')]
      report_attach_failures('launch_fast', target_package, failures, 0, raise_on_fail)
      return False
    if res == SetResult.MISS_INFO:
      client.set_app_info(uid, target_package + ":" + str(self.get_package_version_code(target_package)))
    elif res == SetResult.SET_FILTER_ERR:
      failures = [attach_failure('add_plugin_rule_ex', res,
        detail=f'{target_package}: 过滤规格没下发到 system_server',
        hint='system_server agent 太旧（没有 set_intercept_filter）或拒绝了规格；刷 resource/ 让新 agent 生效')]
      report_attach_failures('launch_fast', target_package, failures, 0, raise_on_fail)
      return False
    elif res not in [SetResult.SET_OK, SetResult.SET_ALREADY]:
      failures = [attach_failure('add_plugin_rule', res, detail=f'{target_package}: 插件规则没挂上',
        hint='NOT_EXISTS=插件未登记(先 register_plugin);SYSTEM_SERVER_ERR=system_server 侧崩了/未就绪')]
      report_attach_failures('launch_fast', target_package, failures, 0, raise_on_fail)
      return False
    self.stop_app(target_package)
    self.start_app(target_package)
    return True

  def launch_with_plugins(self, target_package, plugins, raise_on_fail=False, *, processes=None,
      component_types: ComponentTypes = None):
    uid = self.get_package_uid(target_package)
    if not uid:
      failures = [no_process_failure(target_package, uid)]
      report_attach_failures('launch_with_plugins', target_package, failures, 0, raise_on_fail)
      return False
    try:
      processes, component_types = normalize_launch_filter(processes, component_types)
    except ValueError as exc:
      failures = [attach_failure('launch_filter', detail=str(exc),
        hint='--processes/--component-types 规格不合法（逗号分隔，token 不能为空/不能有非法字符）')]
      report_attach_failures('launch_with_plugins', target_package, failures, 0, raise_on_fail)
      return False
    client = self.client
    process_arg = target_package if uid == SYSTEM_UID else None
    failures = []
    for plugin in plugins:
      try:
        res = _add_plugin_rule(client, plugin.plugin_id, uid, process_arg, target_package,
          processes, component_types)
      except PluginInjectionError as exc:
        failures.append(attach_failure('add_plugin_rule_ex', detail=f'{target_package}: {exc}',
          hint='根服务不支持 add_plugin_rule_ex（launch 过滤）：先更新 albatross_server/核心包'))
        continue
      if res == SetResult.MISS_INFO:
        client.set_app_info(uid, target_package + ":" + str(self.get_package_version_code(target_package)))
      elif res == SetResult.SET_FILTER_ERR:
        failures.append(attach_failure('add_plugin_rule_ex', res,
          detail=f'{target_package}: 过滤规格没下发到 system_server',
          hint='system_server agent 太旧（没有 set_intercept_filter）或拒绝了规格；刷 resource/ 让新 agent 生效'))
      elif res not in [SetResult.SET_OK, SetResult.SET_ALREADY]:
        failures.append(attach_failure('add_plugin_rule', res, detail=f'{target_package}: {plugin.plugin_class}',
          hint='NOT_EXISTS=插件未登记(先 register_plugin);SYSTEM_SERVER_ERR=system_server 侧崩了/未就绪'))
    if failures:
      report_attach_failures('launch_with_plugins', target_package, failures, len(plugins) - len(failures),
        raise_on_fail)
      return False
    self.start_app(target_package)
    return True

  def attach_with_plugins(self, package_or_pid, plugins, init_flags=None, extra_info=None, inject_flags=None,
      raise_on_fail=False, return_load_count=False, reload=False):
    client = self.client
    uid = -1
    failures = []
    if isinstance(package_or_pid, str):
      uid = self.get_package_uid(package_or_pid)
      pids = client.get_java_processes_by_uid(uid)
      if not pids:
        failures.append(no_process_failure(package_or_pid, uid))
    elif type(package_or_pid) == int:
      pids = [package_or_pid]
    else:
      pids = package_or_pid
    if pids and not plugins:
      failures.append(attach_failure('args', detail=f'{package_or_pid}: plugins 为空',
        hint='先 register_plugin 拿到 Plugin 再传进来'))
    success = []
    load_success_count = 0
    if pids and plugins:
      plan = injection_namespace_plan(self.current_agent_namespace())
      agent_dex = self.agent_dex_for(plan.namespace)
      if inject_flags is None:
        inject_flags = self.app_inject_flags
      temp_dir = None
      if inject_flags & InjectFlag.MEMFD:
        temp_dir = self.temp_path
      # reload 时按 dex path 分组：同一个 dex 的多个 entry 只 unload 一次。
      reload_ids = _reload_id_by_dex(plugins) if reload else {}
      for pid in pids:
        res = client.inject_albatross(pid, inject_flags, temp_dir)
        if res >= 0:
          if init_flags is None:
            init_flags = self.app_init_flags
          success_count = 0
          pid_load_success = 0
          unloaded_dex = set()
          for plugin in plugins:
            if reload:
              dex_path = _plugin_dex_key(plugin)
              if dex_path not in unloaded_dex:
                # 按 dex path 整包卸：unload_plugin_dex 的语义就是“这个 dex 的所有 entry”。
                # 不能再按 entry 逐个调——第二个 entry 会把刚重加的第一个又卸掉。
                client.unload_plugin_dex(pid, reload_ids.get(dex_path, plugin.plugin_id))
                unloaded_dex.add(dex_path)
            res = client.load_plugin(pid, agent_dex, None, plan.albatross_class_name,
              plan.agent_class, Configuration.albatross_register_func,
              init_flags, extra_info, plugin.dex_device_dst, plugin.plugin_lib, plugin.plugin_class,
              plugin.plugin_params, plugin.plugin_flags)
            if res in [DexLoadResult.DEX_LOAD_SUCCESS, DexLoadResult.DEX_ALREADY_LOAD] \
                and not (reload and res == DexLoadResult.DEX_ALREADY_LOAD):
              success.append((pid, plugin))
              success_count += 1
              if res == DexLoadResult.DEX_LOAD_SUCCESS:
                load_success_count += 1
                pid_load_success += 1
            elif res == DexLoadResult.DEX_NEED_RESTART:
              # 零 ClassLoader 装载（Route A）：插件类 define 进的是既有 app loader，
              # 同一 loader 内同名类不可重定义 => 代码一变，进程内换不了类。
              failures.append(attach_failure('load_plugin', res, pid=pid,
                detail=f'{plugin.plugin_class} 代码已变更（同 pid 无法换类）',
                hint='零 ClassLoader 装载下热重载不再支持，改用 --restart 重启进程'))
            else:
              # reload 模式下 ALREADY 说明旧实例没被卸掉（进程里还是旧类），不能算成功
              failures.append(attach_failure('load_plugin', res, pid=pid, detail=plugin.plugin_class))
          # 原生侧返回成功 ≠ Java 侧初始化成功：旧库的 21 是"首次失败留下的路径备忘"，
          # 半初始化 agent 的端点也活着。连上去看 API 表才算判完（Wifi1 current_activity
          # 缺失就是这么漏出去的，见 APP_AGENT_PROBE_API 注释）。
          if success_count and self.app_agent_ready(pid) is False:
            failures.append(self._app_agent_not_ready_failure(pid,
              f'load_plugin 返回成功但 Java API 表里没有 {APP_AGENT_PROBE_API}'))
            success = [item for item in success if item[0] != pid]
            load_success_count -= pid_load_success
            success_count = 0
          if success_count:
            if uid < 0:
              uid = client.process_uid(pid)
            callbacks = client.launch_callback.get(uid)
            if callbacks:
              client.invoke_callbacks(callbacks, uid, pid, None)
        else:
          failures.append(attach_failure('inject_albatross', res, pid=pid))
    report_attach_failures('attach_with_plugins', package_or_pid, failures, len(success), raise_on_fail)
    if return_load_count:
      return success, load_success_count
    return success

  def attach_with_plugin_ids(self, package_or_pid, plugins, raise_on_fail=False, reload=False):
    assert self.init_plugin_env
    client = self.client
    failures = []
    if isinstance(package_or_pid, str):
      uid = self.get_package_uid(package_or_pid)
      pids = client.get_java_processes_by_uid(uid)
      if not pids:
        failures.append(no_process_failure(package_or_pid, uid))
    else:
      pids = [package_or_pid]
    if pids and not plugins:
      failures.append(attach_failure('args', detail=f'{package_or_pid}: plugins 为空',
        hint='先 register_plugin 拿到 Plugin 再传进来'))
    success = []
    reload_ids = _reload_id_by_dex(plugins) if reload else {}
    for pid in pids:
      res = client.inject_albatross(pid, self.app_inject_flags, None)
      if res >= 0:
        pid_loaded = 0
        unloaded_dex = set()
        for plugin in plugins:
          if reload:
            dex_path = _plugin_dex_key(plugin)
            if dex_path not in unloaded_dex:
              # 同一个 dex 的多个 entry 只 unload 一次；随后逐个 load_plugin_by_id
              # 把整包 entry 都重加回来（不能每 entry unload 一次，否则互相踩）。
              client.unload_plugin_dex(pid, reload_ids.get(dex_path, plugin.plugin_id))
              unloaded_dex.add(dex_path)
          res = client.load_plugin_by_id(pid, plugin.plugin_id)
          if res in [DexLoadResult.DEX_LOAD_SUCCESS, DexLoadResult.DEX_ALREADY_LOAD] \
              and not (reload and res == DexLoadResult.DEX_ALREADY_LOAD):
            success.append((pid, plugin))
            pid_loaded += 1
          elif res == DexLoadResult.DEX_NEED_RESTART:
            failures.append(attach_failure('load_plugin_by_id', res, pid=pid,
              detail=f'{plugin.plugin_class}(id={plugin.plugin_id}) 代码已变更（同 pid 无法换类）',
              hint='零 ClassLoader 装载下热重载不再支持，改用 --restart 重启进程'))
          else:
            failures.append(attach_failure('load_plugin_by_id', res, pid=pid,
              detail=f'{plugin.plugin_class}(id={plugin.plugin_id})'))
        # 与 attach_with_plugins 同口径：load_plugin_by_id 的 20/21 只代表原生侧装载
        # 调用链走完，Java API 没注册就是"假成功"。
        if pid_loaded and self.app_agent_ready(pid) is False:
          failures.append(self._app_agent_not_ready_failure(pid,
            f'load_plugin_by_id 返回成功但 Java API 表里没有 {APP_AGENT_PROBE_API}'))
          success = [item for item in success if item[0] != pid]
      else:
        failures.append(attach_failure('inject_albatross', res, pid=pid))
    report_attach_failures('attach_with_plugin_ids', package_or_pid, failures, len(success), raise_on_fail)
    return success

  def register_plugin(self, plugin_dex, plugin_class=None, plugin_params: str = None,
      plugin_flags: int = 0, plugin_lib=None, *, rebuild=False, use_cache=True, namespace=None):
    plugin_dex, plugin_class, _ = _prepare_plugin_arg(
      plugin_dex, plugin_class, rebuild=rebuild, use_cache=use_cache)
    plan = injection_namespace_plan(namespace or self.current_agent_namespace())
    plugin_dex, plugin_class = plan.rewrite_plugin(
      plugin_dex, plugin_class, rename_own_classes=plugin_lib is None)
    assert os.path.exists(plugin_dex), plugin_dex
    client = self.client
    plugin_name = os.path.basename(plugin_dex)
    if Configuration.lib_name == 'random':
      dex_map = self.device_config['dex_maps']
      map_name = dex_map.get(plugin_name)
      if not map_name:
        map_name = plugin_name[:3] + generate_random_variable_name(max_length=6) + '.jar'
        dex_map[plugin_name] = map_name
        plugin_name = map_name
        self.update_count += 1
      else:
        plugin_name = map_name
    plugin_dex_device = Configuration.app_plugin_home + plugin_name
    is_update = self._push_plugin_asset(plugin_dex, plugin_dex_device,
      file_type=self.file_type, mode='444', check=True)
    if plugin_lib:
      assert os.path.exists(plugin_lib), plugin_lib
      lib_name = os.path.basename(plugin_lib)
      is_64 = '64' in plugin_lib
      if is_64:
        lib_dst = self.lib_dir + lib_name
      else:
        lib_dst = self.lib32_dir + lib_name
      is_update += self._push_plugin_asset(plugin_lib, lib_dst,
        file_type=self.file_type, check=True)
      plugin_lib = lib_dst

    plugin = Plugin.create(plugin_dex, plugin_class, plugin_lib, plugin_params, plugin_flags)
    plugin_id = plugin.plugin_id
    client.register_plugin(plugin_id, plugin_dex_device, plugin_lib, plugin_class, plugin_params, plugin_flags)
    if plugin_id == plugin.nil_plugin_id:
      plugin_id = client.get_plugin_id(plugin_dex_device, plugin_class)
      plugin.plugin_id = plugin_id
    plugin.dex_device_dst = plugin_dex_device
    if is_update:
      plugin.plugin_updated = True
    return plugin

  def reload_plugin(self, plugin: Plugin):
    """只把插件登记/刷新到 server 的 pluginTable——**不改变进程内状态**。

    要让运行中的进程换成新 dex，用 ``attach(..., reload=True)`` 或
    ``attach_with_plugin_ids(..., reload=True)``（unload_plugin_dex + 按 id 重新加载）。
    """
    assert self.init_plugin_env
    if not plugin.dex_device_dst:
      plugin_dex = plugin.plugin_dex
      plugin_dex_device = Configuration.app_plugin_home + os.path.basename(plugin_dex)
      self._push_plugin_asset(plugin_dex, plugin_dex_device, mode='444')
      plugin.dex_device_dst = plugin_dex_device
    self.client.register_plugin(plugin.plugin_id, plugin.dex_device_dst, None, plugin.plugin_class,
      plugin.plugin_params, plugin.plugin_flags)

  def remove_plugin(self, plugin: Plugin):
    self.client.delete_plugin(plugin.plugin_id)

  def load_system_plugin(self, plugin_dex, plugin_class=None, plugin_params: str = None, plugin_flags: int = 0,
      plugin_lib: str | None = None, *, rebuild=False, use_cache=True, namespace=None):
    """把插件加载进 system_server。

    `namespace` 是核心/系统插件的目标命名空间，不传时自动探测（运行中 agent 的
    实测值，查不到再回退核心包 `namespace.json` 的 `manager_namespace`）。
    设备上装的是改名核心（非 canonical）时，插件 dex 会先按该命名空间改写、
    入口类随之映射，再推送加载——canonical 插件与改名后的系统 agent 共用 JVM 时，
    父类 `.../agent/AlbatrossPlugin` 解析不到，加载必然 `DEX_INIT_FAIL(6)`。
    """
    plugin_dex, plugin_class, _ = _prepare_plugin_arg(
      plugin_dex, plugin_class, rebuild=rebuild, use_cache=use_cache)
    assert os.path.exists(plugin_dex), plugin_dex
    assert self.init_plugin_env
    client = self.client
    target_ns = self._system_plugin_namespace(namespace)
    if target_ns:
      from . import class_map
      if not class_map.is_canonical(target_ns):
        plan = injection_plugin_plan(target_ns)
        # 带 native so 的插件保留 own 类名（Java_<pkg>_<cls> 静态导出不能失配），
        # 与 register_plugin 同一口径。
        plugin_dex, plugin_class = plan.rewrite_plugin(
          plugin_dex, plugin_class, rename_own_classes=plugin_lib is None)
        assert os.path.exists(plugin_dex), plugin_dex
    plugin_dex_device = Configuration.app_plugin_home + os.path.basename(plugin_dex)
    self._push_plugin_asset(plugin_dex, plugin_dex_device, mode='444')
    if plugin_lib:
      assert os.path.exists(plugin_lib), plugin_lib
      pid = client.get_process_pid('system_server')
      if client.get_process_isa(pid) in [RunTimeISA.ISA_X86_64, RunTimeISA.ISA_ARM64]:
        lib_dst_device = self.lib_dir + os.path.basename(plugin_lib)
      else:
        lib_dst_device = self.lib32_dir + os.path.basename(plugin_lib)
      self._push_plugin_asset(plugin_lib, lib_dst_device)
      plugin_lib = lib_dst_device
    res = client.load_system_plugin(plugin_dex_device, plugin_lib, plugin_class, plugin_params, plugin_flags)
    return res in [DexLoadResult.DEX_LOAD_SUCCESS, DexLoadResult.DEX_ALREADY_LOAD]

  def add_plugin_rule(self, plugin: Plugin, target_package, uid=None, processes=None,
      component_types: ComponentTypes = None):
    assert self.init_plugin_env
    if self.update_count:
      self.flush_config()
    if not uid:
      uid = self.get_package_uid(target_package)
    try:
      processes, component_types = normalize_launch_filter(processes, component_types)
    except ValueError as exc:
      raise PluginInjectionError(f'invalid launch filter: {exc}') from exc
    client = self.client
    process_arg = target_package if uid == SYSTEM_UID else None
    res = _add_plugin_rule(client, plugin.plugin_id, uid, process_arg, target_package,
      processes, component_types, timeout=30)
    if res == SetResult.SET_FILTER_ERR:
      raise PluginInjectionError(
        'the launch filter was not applied (SET_FILTER_ERR): the system_server agent is too old '
        '(no set_intercept_filter) or rejected the spec; refresh resource/ and retry')
    if res == SetResult.MISS_INFO:
      extra_info = target_package + ":" + str(self.get_package_version_code(target_package))
      client.set_app_info(uid, extra_info)
      return SetResult.SET_OK
    return res

  def attach(self, package_or_pid, plugin_dex=None, plugin_class=None, plugin_lib=None, plugin_params: str = None,
      plugin_flags: int = 0, init_flags=AlbatrossInitFlags.NONE, extra_info=None, raise_on_fail=False,
      *, rebuild=False, use_cache=True, reload=False, report=None, namespace=None):
    """注入并加载插件；plugin_dex/plugin_class 为 None 时只注入 app_agent(AppApi 的 RPC 可用)。

    plugin_dex 可以是源码目录/`.java`，会自动编译并通过内容指纹缓存复用。

    reload=True 对已加载过该插件的进程做**进程内热重载**：先在 server 的 pluginTable 里
    登记拿到 id（unload/load_by_id 都按 id 查表），再 unload_plugin_dex + load_plugin_by_id
    读新 dex——进程不重启，插件里的 Java 注解 hook 由 Albatross.unloadDex 复原。
    agent dex / base lib 的更新 reload 覆盖不到（进程内换 agent 会让 RPC 命令表悬空），
    仍需 --restart。

    report（可选 dict）回填 reloaded / already_loaded / dex_changed / agent_stale 诊断。
    """
    client = self.client
    failures = []
    success = []
    reloaded = []
    already_loaded = []
    dex_changed = False
    if isinstance(package_or_pid, str):
      uid = self.get_package_uid(package_or_pid)
      pids = client.get_java_processes_by_uid(uid)
      if not pids:
        failures.append(no_process_failure(package_or_pid, uid))
    else:
      pids = [package_or_pid]
    if pids:
      current_namespace = self.current_agent_namespace()
      plan = injection_namespace_plan(namespace or current_namespace)
      if reload and plan.namespace != current_namespace:
        raise PluginInjectionError(
          f'--reload cannot change the framework namespace of a running process '
          f'({current_namespace!r} -> {plan.namespace!r}); use --restart')
      # 显式换名 / reload 时先探测**运行中进程实际加载**的命名空间（agent 是进程级单例，
      # 插件父 loader 是它）。有 RPC 就以 RPC 为准（别的客户端/Manager 注入过的进程，
      # 设备记录可能已经过时）；老 agent 没有该 RPC，退回设备记录 + is_injected。
      if namespace is not None or reload:
        for pid in pids:
          live = self.get_agent_namespace(pid)
          if live is None and self.client.is_injected(pid):
            live = current_namespace
          if live and live != plan.namespace:
            raise PluginInjectionError(
              f'pid {pid} is running framework namespace {live!r}, but this injection targets '
              f'{plan.namespace!r}; a live process cannot switch namespace — use --restart '
              f'(or --namespace {live})')
      plugin_dex, plugin_class, _ = _prepare_plugin_arg(
        plugin_dex, plugin_class, rebuild=rebuild, use_cache=use_cache)
      if plugin_dex:
        plugin_dex, plugin_class = plan.rewrite_plugin(
          plugin_dex, plugin_class, rename_own_classes=plugin_lib is None)
        assert os.path.exists(plugin_dex), plugin_dex
        plugin_dex_device = Configuration.app_plugin_home + os.path.basename(plugin_dex)
        dex_changed = bool(self._push_plugin_asset(plugin_dex, plugin_dex_device,
          file_type=self.file_type, mode='444'))
        if reload and not plugin_class:
          # unload/load_by_id 靠 (dex, class) 在 pluginTable 里查 id，类名缺失时服务端
          # 收到的空串会变成 nullptr（Str() 语义），既查不到也没法重载
          raise ValueError('reload=True requires plugin_class (or a <dex>.json sidecar): '
                           'the plugin id is keyed by dex + class')
        if reload:
          # 单 entry 的 attach 只能拿到一个 plugin_id；而根服务的 unload_plugin_dex
          # 是按 dex path **整包卸载**。同一个 dex 还有别的已登记插件时，直接 reload
          # 会把兄弟插件一起卸掉且不会重加——这里 fail-closed，要求调用方用
          # attach_with_plugin_ids/attach_with_plugins 把整包 entry 一起传进来。
          siblings = [p for p in Plugin.plugin_tables.values()
                      if _plugin_dex_key(p) == plugin_dex_device
                      and p.plugin_class != plugin_class]
          if siblings:
            raise PluginInjectionError(
              f'reload=True would unload the whole dex {plugin_dex_device}, which is shared by '
              f'{len(siblings) + 1} plugin entries; pass all of them to attach_with_plugin_ids/'
              f'attach_with_plugins (or use --restart) so every entry is re-added')
      elif plugin_class or plugin_lib:
        raise ValueError('plugin_class/plugin_lib require plugin_dex (pass none of them for agent-only attach)')
      else:
        plugin_dex_device = None
      for pid in pids:
        res = client.inject_albatross(pid, self.app_inject_flags, None)
        if res < 0:
          failures.append(attach_failure('inject_albatross', res, pid=pid))
          continue
        if plugin_lib:
          assert os.path.exists(plugin_lib), plugin_lib
          if client.get_process_isa(pid) in [RunTimeISA.ISA_X86_64, RunTimeISA.ISA_ARM64]:
            lib_dst_device = self.lib_dir + os.path.basename(plugin_lib)
          else:
            lib_dst_device = self.lib32_dir + os.path.basename(plugin_lib)
          self._push_plugin_asset(plugin_lib, lib_dst_device)
        else:
          lib_dst_device = None
        agent_dex = self.agent_dex_for(plan.namespace)
        time.sleep(1)
        if reload and plugin_dex_device:
          # 只初始化 agent：plugin_dex=None 时 AppInjectAgent 直接走 "no plugin, agent only"，
          # 避免插件的 load() 在旧实例上先跑一遍再被卸载。
          res = client.load_plugin(pid, agent_dex, None, plan.albatross_class_name,
            plan.agent_class, Configuration.albatross_register_func,
            init_flags, extra_info, None, None, None, None, 0)
          if res not in [DexLoadResult.DEX_LOAD_SUCCESS, DexLoadResult.DEX_ALREADY_LOAD]:
            failures.append(attach_failure('load_plugin', res, pid=pid, detail='app_agent (reload)'))
            continue
          # 设备路径必须与常规注入路径一致：unload_plugin_dex 按 pluginTable 里的 dex 路径
          # 找 loader，换了路径就查不到、变成再加载一份（旧实例继续活着）。
          client.register_plugin(Plugin.nil_plugin_id, plugin_dex_device, lib_dst_device, plugin_class,
            plugin_params, plugin_flags)
          plugin_id = client.get_plugin_id(plugin_dex_device, plugin_class)
          if plugin_id < 0:
            failures.append(attach_failure('reload_plugin', pid=pid,
              detail=f'{plugin_class} 未登记进 pluginTable',
              hint='register_plugin 未返回 id；改用 --restart 重启进程'))
            continue
          unload_res = client.unload_plugin_dex(pid, plugin_id)
          res = client.load_plugin_by_id(pid, plugin_id)
          if res == DexLoadResult.DEX_LOAD_SUCCESS:
            if self.app_agent_ready(pid) is False:
              failures.append(self._app_agent_not_ready_failure(pid,
                f'reload 后 load_plugin_by_id 返回成功但 Java API 表里没有 {APP_AGENT_PROBE_API}'))
            else:
              success.append(pid)
              reloaded.append(pid)
          elif res == DexLoadResult.DEX_NEED_RESTART:
            failures.append(attach_failure('reload_plugin', res, pid=pid,
              detail=f'{plugin_class} 代码已变更（同 pid 无法换类）',
              hint='零 ClassLoader 装载下热重载不再支持（类钉在既有 app loader 的类表里），'
                   '改用 --restart 重启进程后再注入'))
          else:
            failures.append(attach_failure('reload_plugin', res, pid=pid,
              detail=f'{plugin_class} (unload={result_name(unload_res)})',
              hint='卸载后重新加载失败：确认新 dex 里有该插件类；必要时用 --restart'))
          continue
        res = client.load_plugin(pid, agent_dex, None, plan.albatross_class_name,
          plan.agent_class, Configuration.albatross_register_func,
          init_flags, extra_info, plugin_dex_device, lib_dst_device, plugin_class, plugin_params,
          plugin_flags)
        if res in [DexLoadResult.DEX_LOAD_SUCCESS, DexLoadResult.DEX_ALREADY_LOAD]:
          # 原生侧成功 ≠ Java 侧成功（旧库第二次回 21、半初始化 agent 端点也活着）：
          # 连上去确认 agent 的 Java API 真的注册了，否则按注入失败报出来。
          if self.app_agent_ready(pid) is False:
            failures.append(self._app_agent_not_ready_failure(pid,
              f'load_plugin -> {result_name(res)} 但 Java API 表里没有 {APP_AGENT_PROBE_API}'))
          else:
            success.append(pid)
            if res == DexLoadResult.DEX_ALREADY_LOAD:
              already_loaded.append(pid)
        else:
          hint = None
          if plan.renamed and res in (DexLoadResult.DEX_INIT_FAIL,
          DexLoadResult.DEX_CLASS_NO_FIND):
            hint = (f'agent/plugin namespace mismatch: this run pushed {plan.namespace!r} but '
                    f'the process may have been injected with {current_namespace!r}; '
                    f'use --restart (or --namespace {current_namespace})')
          failures.append(attach_failure('load_plugin', res, pid=pid, detail=plugin_class,
            hint=hint))

    if report is not None:
      report['reloaded'] = reloaded
      report['already_loaded'] = already_loaded
      report['dex_changed'] = dex_changed
      # 失败明细（含 stage/result/hint）：冒烟脚本要断言 DEX_NEED_RESTART 这类具体结果
      report['failures'] = list(failures)
      if reloaded:
        stale = [pid for pid in reloaded if self.agent_mapping_stale(pid)]
        if stale:
          report['agent_stale'] = stale
    report_attach_failures('attach', package_or_pid, failures, len(success), raise_on_fail)
    return success

  def forward_tcp(self, local_port, device_port=None, keep=False):
    if device_port is None:
      device_port = local_port
    return self.forward(local_port, "tcp:%d" % device_port, keep=keep)

  def remote_ports(self, remote_port):
    device_name = getattr(self, 'adb_device_id', self.device_id)
    port_list = []
    if type(remote_port) == int:
      remote_port = 'tcp:' + str(remote_port)
    for s, lp, rp in self.forward_list():
      if rp == remote_port and s == device_name:
        if not lp.startswith(('tcp:', 'udp:')):
          continue
        try:
          local_port = int(lp[4:])
        except ValueError:
          continue
        port_list.append(local_port)
    return port_list

  def get_forward_port(self, remote_port, not_check=True):
    if isinstance(remote_port, int):
      remote_port = 'tcp:' + str(remote_port)
    forward_lock = getattr(self, '_forward_lock', None)
    if forward_lock is None:
      forward_lock = self._forward_lock = threading.RLock()
    with forward_lock:
      if getattr(self, '_forward_closed', False):
        raise RuntimeError(f'device {self.device_id} is closed')
      transport_id = getattr(self, 'adb_device_id', self.device_id)
      for s, lp, rp in self.forward_list():
        if rp != remote_port or s != transport_id or not lp.startswith('tcp:'):
          continue
        try:
          local_port = int(lp[4:])
        except ValueError:
          continue
        if not_check or is_socket_port_open("127.0.0.1", local_port):
          return local_port

      ret_code, output = self.adb_cmd('forward', 'tcp:0', remote_port, timeout=10)
      if ret_code == 0:
        text = output.decode('utf-8', errors='replace').strip()
        for line in reversed(text.splitlines()):
          match = re.fullmatch(r'(?:tcp:)?(\d+)', line.strip())
          if match:
            local_port = int(match.group(1))
            self._owned_forward_ports.add(local_port)
            return local_port
        for s, lp, rp in reversed(self.forward_list()):
          if s == transport_id and rp == remote_port and lp.startswith('tcp:'):
            try:
              local_port = int(lp[4:])
            except ValueError:
              continue
            self._owned_forward_ports.add(local_port)
            return local_port
        logger.warning('adb allocated a forward for %s but returned no local port', self.device_id)
        return None

      # Older adb versions may not support tcp:0. Release the reservation before
      # invoking adb and retry only failed local binds a bounded number of times.
      for _ in range(3):
        with get_available_port() as local_port:
          pass
        if self.forward(local_port, remote_port) == 0:
          return local_port
      logger.warning('failed to allocate forward for %s', self.device_id)
      return None

  def remove_albatross_port(self, timeout=None):
    forward_lock = getattr(self, '_forward_lock', None)
    if forward_lock is None:
      forward_lock = self._forward_lock = threading.RLock()
    with forward_lock:
      if timeout is None:
        forwards = self.forward_list()
      else:
        ret_code, output = self.adb_cmd("forward", "--list", timeout=timeout)
        if ret_code != 0:
          return
        forwards = []
        transport_id = getattr(self, 'adb_device_id', self.device_id)
        for line in output.decode("utf-8", errors="replace").strip().splitlines():
          fields = line.strip().split()
          if len(fields) == 3 and fields[0] == transport_id:
            forwards.append(fields)
      transport_id = getattr(self, 'adb_device_id', self.device_id)
      for s, lp, rp in forwards:
        if re.findall('localabstract:albatross_\\d+', rp) and s == transport_id:
          kwargs = {'timeout': timeout} if timeout is not None else {}
          ret_code, _ = self.adb_cmd('forward', '--remove', lp, **kwargs)
          if ret_code != 0:
            continue
          if lp.startswith('tcp:'):
            try:
              self._owned_forward_ports.discard(int(lp[4:]))
            except ValueError:
              pass

  def remove_forward_port(self, port, timeout=10):
    forward_lock = getattr(self, '_forward_lock', None)
    if forward_lock is None:
      forward_lock = self._forward_lock = threading.RLock()
    with forward_lock:
      if isinstance(port, int):
        port = 'tcp:' + str(port)
      kwargs = {'timeout': timeout} if timeout is not None else {}
      ret_code, _ = self.adb_cmd('forward', '--remove', port, **kwargs)
      if ret_code != 0:
        return False
      if isinstance(port, str) and ':' in port:
        try:
          self._owned_forward_ports.discard(int(port.split(':', 1)[1]))
        except ValueError:
          pass
      return True

  def dumpui(self, path=None):
    try:
      ret_str = self.shell("uiautomator dump /data/local/tmp/uidump.xml")
      if not ret_str.startswith("UI hierchary dumped to"):
        return False
      if path:
        return self.adb_cmd('pull', '/data/local/tmp/uidump.xml', path)[0] == 0
      else:
        return self.shell('cat /data/local/tmp/uidump.xml')
    except:
      return False

  def get_app_main_activities(self, pkg):
    ret_str = self.run_as_shell(
      "dumpsys package " + pkg + " | grep -A20 android.intent.action.MAIN:")  # + " | grep android.intent.action.MAIN:"
    res = ret_str.split("android.intent.action.MAIN:")
    if len(res) > 1:
      activities = re.findall(pkg + r'/[\w.]+', res[1])
      return activities
      # str_list = (re.match("(\\s+[\\da-f]+\\s+[\\w/.]+)+", res[1]).group(0).strip().split())
      # activities = [val for idx, val in enumerate(str_list) if idx & 1]
      # return activities
    return []

  def get_app_main_activity(self, pkg):
    cmd = f"{{ cmd package resolve-activity --brief {pkg} 2>/dev/null || dumpsys package {pkg}; }} |  grep -E '^[a-zA-Z0-9_.]+/[a-zA-Z0-9_.]+$' | head -n1"
    res = self.run_as_shell(cmd)
    return res.strip()

  def start_activity(self, pkg_activity, action=None):
    command = "am start -n {}".format(pkg_activity)
    if action:
      command += ' -a ' + action
    # command = self.cmd + 'shell am start -n {}/{}'.format(pkg_name, activity)
    ret_str = self.run_as_shell(command)
    if self.ret_code == 0 and "Error type" not in ret_str:
      return True
    else:
      return False

  def stop_app(self, target_package):
    command = self.run_as_shell("am force-stop " + target_package)
    if self.ret_code == 0:
      return True
    return False

  def get_package_info(self, package):
    info_string = self.run_as_shell(
      "dumpsys package " + package + " | grep -E 'userId|appId|versionCode|minSdk|targetSdk|versionName|dataDir' | head -n 20")
    if "Unable to find" in info_string:
      return None
    if 'Error with' in info_string:
      return None
    uid_s = re.findall(r'(?:userId|appId)=(\S*)', info_string)
    if len(uid_s) > 2:
      return None
    attrs = [
      "versionCode",
      "minSdk",
      "targetSdk",
      "versionName",
      "dataDir",
      # 'package',
    ]
    try:
      result = {'uid': uid_s[0]}
      for attr in attrs:
        val = re.search(attr + "=(\\S*)", info_string).groups()[0]
        result[attr] = val
      return result
    except:
      return None

  def package_apk_path(self, package):
    package_pattern = re.compile("package:(\\S+)")
    package_strs = self.shell("pm path " + package)
    return package_pattern.findall(package_strs)

  def dump_apk(self, package, output_path, overwrite=False):
    if not output_path.endswith(".apk"):
      package_info = self.get_package_info(package)
      versionName = package_info["versionName"]
      output_path = os.path.join(output_path, package + "_" + versionName + ".apk")
    paths = self.package_apk_path(package)
    if len(paths) == 1:
      dir_path = os.path.dirname(output_path)
      if dir_path and not os.path.exists(dir_path):
        os.makedirs(dir_path, exist_ok=True)
      if not os.path.exists(output_path) or overwrite:
        if not self.pull_file(paths[0], output_path, check=True):
          shutil.rmtree(output_path)
          return None
      return output_path
    else:
      if not os.path.exists(output_path):
        os.makedirs(output_path)
      elif not overwrite:
        return output_path.rstrip('/')
      if output_path[-1] != '/':
        output_path += "/"
      for path in paths:
        if not self.pull_file(path, output_path):
          shutil.rmtree(output_path)
          return None
    return output_path.rstrip('/')

  def start_app(self, target_package):
    main_activity = self.get_app_main_activity(target_package)
    if self.start_activity(main_activity):
      return True
    activities = self.get_app_main_activities(target_package)
    if activities:
      for activity in activities:
        if activity == main_activity:
          continue
        if self.start_activity(activity):
          return True
    else:
      return False

  def is_app_install(self, pkg):
    return pkg in self.get_user_packages(include_disabled=True)

  def install_if_not_exist(self, package, apk, version_code=None, ignore_gt=False):
    """设备上没装（或版本与目标不同）时安装，返回本次是否真的装成功。

    ``apk`` 支持 split 包：单个 apk、apk 列表，或含 ``*.apk`` 的目录（``dump_apk`` 的产物），
    多文件一次装齐（见 silence_install）。设备上版本比目标高时默认先卸载再装；
    ``ignore_gt`` 保持现状不装。
    """
    apk_files = _apk_file_list(apk)
    try:
      v = self.get_package_version_code(package)
    except:
      v = self.get_package_version_code(package)
    if v:
      if not version_code:
        return False
      if v == int(version_code):
        return False
      if v > int(version_code):
        if ignore_gt:
          return False
        else:
          self.uninstall_package(package, f'version to is greater than target {version_code}')
    if self.brand not in [DeviceBrand.Aosp, DeviceBrand.Google]:
      # 包名已知：直接校验安装后的 native lib（免去 pm list packages 前后快照）
      res = self.silence_install(apk_files, package=package)
    else:
      command = 'install' if len(apk_files) == 1 else 'install-multiple'
      # adb install 会先把 apk 推上去再跑 pm：不传 timeout 时实际落到 run_shell 的
      # 默认 20s，大包必然被误杀（见 _transfer_timeout）。
      install_timeout = self._file_transfer_timeout(apk_files) + 120
      ret_code, output = self.adb_cmd(command, '-r', '-d', '-t', *apk_files,
        timeout=install_timeout)
      res = output.decode('utf-8', errors='replace') if isinstance(output, bytes) else str(output)
      if ret_code != 0 and 'Failure' not in res:
        # 传输层失败（设备掉线/超时）没有 pm 的 Failure 行，补一条便于调用方统一判定
        res = f'Failure [adb return code {ret_code}] {res}'
    if 'Success' not in res:
      logger.error(f'device {self.device_id} install {package} failed: {res.strip()}')
      return False
    return True

  def get_user_packages(self, include_disabled=False, include_system=False):
    if include_disabled:
      option = []
    else:
      option = ['-e']
    if not include_system:
      option.append('-3')
    pkgs = self.run_as_shell('pm list packages ' + ' '.join(option))
    return pkg_pattern.findall(pkgs)

  def home(self):
    return self.shell("input keyevent 3")

  def switch_app(self):
    return self.shell('input keyevent KEYCODE_APP_SWITCH')

  @cached_property
  def sdk_version(self):
    try:
      sdk = int(self.shell("getprop ro.build.version.sdk"))
      return sdk
    except:
      return cached_property.nil_value

  base_activity_pattern = re.compile(
    r"Run\s#\d+:\sActivityRecord{\w+\s\w+\s([\w\.]+/[\w\.]+)"
  )

  def get_activity_stack(self, pkg=None):
    rstr = self.shell("dumpsys activity | grep -i run")
    if "Illegal" in rstr:
      rstr = self.shell('dumpsys activity | grep -i run')
    if pkg:
      pattern = re.compile(
        r"Run\s#\d+:\sActivityRecord{\w+\s\w+\s(%s/[\w\.]+)" % (pkg)
      )
    else:
      pattern = self.base_activity_pattern
    result = pattern.findall(rstr)
    return result

  def top_app(self):
    res = self.shell("dumpsys window | grep mCurrentFocus")
    if res:
      result = re.findall(r'([\w.]+)/([\w.$]+)', res)
      if result:
        # dumpsys window can print both a global/current value and one or more
        # display-scoped mCurrentFocus values.  The first line may therefore be
        # stale or from another focus owner; keep the last non-null window focus
        # reported by WindowManager.
        return result[-1]
    # cmd = self.cmd + 'shell "dumpsys activity | grep mFoc"'
    # cmd = self.cmd + 'shell  "dumpsys window | grep mCurrentFocus"'
    stack = self.get_activity_stack()
    if not stack:
      # cmd = self.cmd + 'shell " dumpsys activity | grep -i mResumedActivity"'
      rstr = self.shell('dumpsys activity | grep -i mResumedActivity')
      stack = resume_activity_pattern.findall(rstr)
    if stack:
      top_stack = stack[0].split("/")
      return top_stack[0], top_stack[1]
    return None, None

  def _device_file_size(self, path):
    """设备侧文件字节数；取不到（权限/不存在/输出异常）返回 None。

    目录也返回目录项大小（~4096B），对超时估算来说等价于"小对象"。
    """
    cmd = 'stat -c %s ' + shlex.quote(str(path))
    for runner in (self.shell, self.root_shell):
      try:
        out = runner(cmd, timeout=15)
      except Exception:
        continue
      text = str(out or '').strip()
      if text.isdigit():
        return int(text)
      if 'No such' in text:
        return None
    return None

  def pull_file(self, src_android, dst_pc, is_del=False, check=False):
    # check 保留仅为兼容旧调用方；完整性校验始终执行（无法判定时按成功处理）。
    # 拉取超时按设备侧体积估：adb_cmd 不传 timeout 时实际落到 run_shell 的默认 20s，
    # 几百 MB 的 apk（dump_apk 的常用路径）必然被误杀（见 _transfer_timeout）。
    pull_timeout = _transfer_timeout(self._device_file_size(src_android),
                                     self._transfer_rate(), fixed=120)
    # command = self.cmd + ' pull "{}" "{}"'.format(src_android, dst_pc)
    ret_code, res = self.adb_cmd('pull', src_android, dst_pc, timeout=pull_timeout)
    if ret_code != 0:
      if 'Permission denied' in str(res) and self.is_root:
        self.shell('mkdir -p /data/local/tmp/pull')
        dst_mv = '/data/local/tmp/pull/' + os.path.basename(src_android)
        # if src_android[-1] == '/':
        #   dst_mv = '/data/local/tmp/pull/' + os.path.basename(src_android)
        # else:
        #   dst_mv = '/data/local/tmp/pull'
        self.root_shell('cp -r {} {}'.format(src_android, dst_mv))
        self.root_shell('chown -R shell:shell ' + dst_mv)
        # if src_android[-1] != '/':
        #   command = self.cmd + ' pull "{}" "{}"'.format(dst_mv + '/' + os.path.basename(src_android), dst_pc)
        # else:
        # command = self.cmd + ' pull "{}" "{}"'.format(dst_mv, dst_pc)
        ret_code, res = self.adb_cmd('pull', dst_mv, dst_pc, timeout=pull_timeout)
        self.root_shell('rm -rf {}'.format(dst_mv))
        if ret_code != 0:
          return False
      else:
        return False
    # 命令成功不代表内容完整,拉取后按 md5 比对设备侧与本地落点;
    # 目录拉取或任一侧取不到 md5 时无法判定,退回旧行为按成功处理。
    if self.pulled_file_matches(src_android, dst_pc) is False:
      logger.error(f'pull {src_android} -> {dst_pc} 内容不完整(md5 不一致),按失败处理')
      return False
    if not is_del:
      return True
    ret_code, _ = self.shell('rm -rf ' + shlex.quote(str(src_android)), return_code=True)
    if ret_code == 0:
      return True
    else:
      return False

  def screenshot(self, path):
    command = "screencap -p  /sdcard/screen.png"
    self.run_as_shell(command)
    if self.ret_code:
      return False
    dirpath = os.path.dirname(path)
    if dirpath and not os.path.exists(dirpath):
      os.makedirs(dirpath)
    return self.pull_file("/sdcard/screen.png", path)

  def get_package_uid(self, pkg):
    ret_str = self.run_as_shell(
      'dumpsys package ' + pkg + " | grep -E 'userId=|appId=' | head -n 20 ; pm list package | grep " + pkg)  # uid=|
    res = re.findall(r'(?:appId|uid|userId)=(\d+)', ret_str)
    if res and len(set(res)) == 1 and 'package:' + pkg in ret_str:
      return int(res[0])
    return None

  def get_package_uid_and_version(self, pkg):
    ret_str = self.run_as_shell(
      'dumpsys package ' + pkg + " | grep -E 'userId=|appId=|versionCode=' | head -n 20; pm list package | grep " + pkg)  # uid=|
    uid_match = re.findall(r'(?:appId|uid|userId)=(\d+)', ret_str)
    version_match = re.findall(r'versionCode=(\d+)', ret_str)
    if version_match and len(version_match) < 3 and uid_match and 'package:' + pkg in ret_str:
      return int(uid_match[0]), int(version_match[0])
    return None, None

  def get_package_version_code(self, pkg, cached=True, uninstall_corrupt=False):
    ret_str = self.run_as_shell(
      'dumpsys package ' + pkg + " | grep versionCode= | head -n 10 ; pm list package | grep " + pkg)
    if not ret_str:
      return False
    res = re.findall(r'versionCode=(\d+)', ret_str)
    if res and len(res) < 3:
      version = int(res[0])
      if 'package:' + pkg not in ret_str.split():
        if uninstall_corrupt:
          self.shell('pm uninstall ' + pkg)
        return None
      return version
    return None

  def uninstall_package(self, pkg, reason=None):
    logger.info(f'device {self.device_id}  uninstall {pkg} by {reason}')
    self.adb_cmd(f'uninstall', pkg)

  def __repr__(self):
    return "Device: {}".format(self.device_id)

  cached_public_ip_address = None

  def get_public_ip_address(self):
    ip = self.cached_public_ip_address
    if ip:
      return ip
    try:
      ip = self.shell(
        "echo -e 'GET /ip HTTP/1.1\nHost: ifconfig.me\nConnection: close\n\n' | nc ifconfig.me 80 | grep -oE '([0-9]{1,3}\\.){3}[0-9]{1,3}'",
        timeout=15)
    except:
      return self.connect_ip
    if ip:
      self.cached_public_ip_address = ip
    else:
      return self.cached_public_ip_address
    return ip

  def get_device_ip(self):
    ip_pattern = r"\b(?:\d{1,3}\.){3}\d{1,3}\b"
    for cmd in ['ip addr show wlan0', 'ifconfig wlan0', 'ip addr']:
      result = self.shell(cmd)
      if self.ret_code:
        continue
      ips = re.findall(ip_pattern, result)
      # 过滤无效 IP（排除 0.0.0.0、127.0.0.1 等非局域网 IP）
      valid_ips = [
        ip for ip in ips
        if not ip.startswith("0.") and '.255' not in ip
           and not ip.startswith("127.") and 1 <= int(ip.split(".")[0]) <= 223
      ]
      if valid_ips:
        return valid_ips[0]
    return None

  connect_ip = None
  tcp_port = 5555

  def get_connect_device_id(self):
    return self.adb_device_id

  def update_ip(self):
    ip = self.get_device_ip()
    if ip and self.connect_ip != ip:
      self.connect_ip = ip
      return True
    return False

  def switch_to_ip_connect(self):
    if not self.usb_mode:
      return False
    ip = self.get_device_ip()
    if not ip:
      ip = self.connect_ip
    if not ip:
      return False
    usb_server_port = AdbConfig.adb_server_ports[0]
    run_adb(
      'tcpip', str(self.tcp_port), device_id=self.device_id,
      server_port=usb_server_port,
    )
    for z in range(2):
      endpoint = ip + ":" + str(self.tcp_port)
      if try_connect(endpoint):
        time.sleep(0.3)
        for i in range(2):
          server_port = adb_server_port_for(endpoint)
          _, ret = run_adb(
            'shell', 'echo hello', device_id=endpoint, server_port=server_port,
          )
          if b'hello' in ret:
            self._set_adb_transport(endpoint, server_port)
            self.connect_ip = ip
            return True
          elif not i:
            time.sleep(1)
    return False

  def switch_to_usb_connect(self):
    if not self.usb_mode:
      return False
    if self.adb_device_id != self.device_id:
      usb_server_port = AdbConfig.adb_server_ports[0]
      ret_code, bs = run_adb(
        'shell', 'echo hello', device_id=self.device_id,
        server_port=usb_server_port,
      )
      if b'hello' in bs:
        self._set_adb_transport(self.device_id, usb_server_port)
        endpoint = f'{self.connect_ip}:{self.tcp_port}'
        if AdbConfig.adb_transport_owner:
          disconnect_code, _ = _adb_disconnect(endpoint)
          _record_disconnect_outcome(endpoint, disconnect_code == 0)
        else:
          logger.info(f'adb disconnect {endpoint} skipped in non-owner process')
        return True
    return False

  def get_ram_size(self):
    ram_output = self.shell("cat /proc/meminfo | grep MemTotal")
    if not ram_output:
      return None
    # 提取数字（KB）
    ram_kb = re.findall(r'\d+', ram_output)
    if not ram_kb:
      logger.info("未解析到RAM大小")
      return None
    # 转换为GB（1GB = 1024*1024 KB）
    ram_gb = int(ram_kb[0]) / (1024 * 1024)
    return round(ram_gb, 2)

  def get_rom_size(self):
    """
    获取设备ROM信息：返回总ROM大小、用户可用ROM大小（/data分区），单位：GB（保留两位小数）
    """
    rom_info = {
      "total_rom": None,
      "available_rom": None
    }
    df_output = self.shell('df -h /data | grep /data')
    if df_output:
      parts = df_output.split()
      if len(parts) >= 2:
        size_str = parts[1]
        # Size列（总可用分区大小）
        avail_size = parts[3]
        if 'G' in avail_size:
          rom_info["available_rom"] = int(avail_size.replace('G', ''))
        elif 'M' in avail_size:
          rom_info["available_rom"] = round(float(avail_size.replace('M', '')) / 1024, 2)
        rom_info['total_rom'] = size_str
        return rom_info
    # 1. 获取总ROM大小（通过分区总块数）
    total_rom_output = self.root_shell("cat /proc/partitions | grep -E 'mmcblk0$|sd[a-z]$'")
    if total_rom_output:
      # 提取数字（KB），取最后一列前的数字
      total_rom_kb = re.findall(r'\d+', total_rom_output)
      if total_rom_kb and len(total_rom_kb) >= 3:
        rom_info["total_rom"] = str(round(max([int(i) for i in total_rom_kb]) / (1024 * 1024), 2)) + "G"
    return rom_info

  def _push_apks_for_install(self, apk_files, timeout):
    """把一组 apk 推到 /data/local/tmp，返回远端路径列表；任一没推上去返回 None。

    不同目录下的同名 apk（两个包各自的 ``base.apk``）加序号前缀，避免后一个覆盖前一个、
    让安装拿到内容不符的分片。推送按内容判等（push_file_ex），重复装同一组 apk 不重传。
    ``timeout`` 是安装阶段每条命令的超时；推送在此基础上再加固定余量，并且不小于
    按该分片体积估出来的值（大包单个分片本身就可能要传十几分钟）。
    """
    remote_paths = []
    used_names = set()
    for index, apk in enumerate(apk_files):
      name = os.path.basename(apk)
      if name in used_names:
        name = f'{index}_{name}'
      used_names.add(name)
      remote = '/data/local/tmp/' + name
      push_timeout = max((timeout or 0) + 120, self._file_transfer_timeout(apk))
      status = self.push_file_ex(apk, remote, timeout=push_timeout)
      if status == PushStatus.FAILED:
        logger.warning(f'device {self.device_id} push {apk} -> {remote} failed, skip install')
        return None
      remote_paths.append(remote)
    return remote_paths

  def _install_split_apks(self, shell, apk_files, remote_paths, timeout):
    """split 包一次装齐：pm install-create → install-write × N → install-commit。

    与 ``adb install-multiple`` 在 host 侧拆的是同一条 session 路径。**不能**用
    ``pm install-multiple``：Android 13 起 ``pm`` 只是 ``cmd package`` 的转发，没有这个子命令
    （直接调返回 ``Unknown command: install-multiple``，install-create/write/commit 全版本都有）。
    """
    res = shell('pm install-create -r -t', timeout=timeout)
    match = re.search(r'session \[(\d+)\]', res)
    if not match:
      return res
    session_id = match.group(1)
    for apk, remote in zip(apk_files, remote_paths):
      write_cmd = (f'pm install-write -S {os.path.getsize(apk)} {session_id} '
                   f'{shlex.quote(os.path.basename(apk))} {shlex.quote(remote)}')
      write_res = shell(write_cmd, timeout=timeout)
      if 'Success' not in write_res:
        # 写失败要主动 abandon，否则 session 占着设备上的暂存空间直到超时回收
        shell(f'pm install-abandon {session_id}', timeout=timeout)
        return write_res
    return shell(f'pm install-commit {session_id}', timeout=timeout)

  def _package_paths_snapshot(self):
    """``pm list packages -f -3`` -> {包名: 当前 base.apk 路径}；失败返回 None。

    升级安装会换 ``/data/app/~~xxx/<pkg>-<hash>/`` 目录（2026-11-18 实测），所以安装
    前后各取一份、按 codePath 差异就能唯一认出这次装的包——不需要 aapt，也不需要
    解析 APK 的二进制 AndroidManifest。
    """
    try:
      out = self.shell('pm list packages -f -3', timeout=30)
    except Exception as exc:
      logger.debug('device %s: pm list packages failed: %s', self.device_id, exc)
      return None
    snapshot = {}
    for line in (out or '').splitlines():
      line = line.strip()
      if not line.startswith('package:'):
        continue
      path, sep, pkg = line[len('package:'):].rpartition('=')
      if sep and pkg:
        snapshot[pkg] = path
    return snapshot or None

  def _installed_package_by_diff(self, before):
    """安装前后快照里 codePath 变化/新增的**唯一**包名；不唯一/拿不到返回 None。"""
    after = self._package_paths_snapshot()
    if before is None or after is None:
      return None
    changed = [pkg for pkg, path in after.items() if before.get(pkg) != path]
    if len(changed) != 1:
      logger.debug('device %s: cannot identify installed package (changed=%d)',
        self.device_id, len(changed))
      return None
    return changed[0]

  def _installed_lib_report(self, package, lib_dir, shell):
    """读包安装目录 ``lib/<abi>/*.so`` 的 ``name|size|前4字节``；不可校验返回 None。

    None 表示"没有可校验的产物**或探测不可信**"：包没装成，`extractNativeLibs=false`
    时 APK 里的 lib 不解包（没有 lib 目录，或目录存在但为空），或探测命令失败/超时/
    被 su 拒绝/输出被截断（哨兵缺失）。调用方应跳过校验而不是判失败——把探测失败当成
    "lib 全 missing"会让正常安装被判坏并多余重装。
    """
    try:
      out = shell('pm path ' + shlex.quote(package), timeout=30)
    except Exception as exc:
      logger.debug('device %s: pm path %s failed: %s', self.device_id, package, exc)
      return None
    apk_path = None
    for line in (out or '').splitlines():
      line = line.strip()
      if line.startswith('package:'):
        apk_path = line[len('package:'):]
        break
    if not apk_path:
      return None
    lib_path = os.path.dirname(apk_path) + '/lib/' + lib_dir
    # od -N4 只读前 4 字节：全零就是现场 "bad ELF magic: 00000000" 的形态。
    # 命令里**不能出现单引号**：shell(su_cmd=True) 只在命令不含 ' 时用 `su -c '<cmd>'`
    # （单引号保护 $p/$(...)）；含 ' 会退化成 `su -c "<cmd>"`，变量在外层 shell 就被
    # 展开，探测结果全空（实测把 7 个 lib 全判成 missing）。这里用 `m=$(...)` 中转，
    # 只用双引号。
    # 首尾哨兵：超时/被 su 拒绝时输出为空或半截（见 run_shell 的超时返回），不出现
    # 哨兵就说明探测不可信；下游把空报告当"全部 missing"会误判正常安装。
    # `$p` 一律加双引号：lib 名含空格/glob 字符时裸引用会漏读（glob 仍靠 [ -f ] 过滤）。
    q = _shell_dq(lib_path)
    probe = (
      "if [ -d {q} ]; then echo __LIB_PROBE_OK__; "
      "for p in {q}/*.so; do [ -f \"$p\" ] || continue; "
      "m=$(od -An -tx1 -N4 \"$p\" | tr -d \" \\n\"); "
      "echo \"$(basename \"$p\")|$(stat -c %s \"$p\")|$m\"; "
      "done; echo __LIB_PROBE_END__; else echo __NO_LIB_DIR__; fi").format(q=q)
    out = shell(probe, timeout=60) or ''
    if '__NO_LIB_DIR__' in out:
      return None
    if '__LIB_PROBE_OK__' not in out or '__LIB_PROBE_END__' not in out:
      logger.debug('device %s: lib probe for %s untrusted (timeout/su denied/truncated): %r',
        self.device_id, package, out[:80])
      return None
    return _parse_installed_lib_report(out)

  def silence_install(self, pkg_path, clear_cache=False, use_root=True, timeout=None,
      verify_libs=True, verify_retries=2, package=None):
    """不弹安装界面的静默安装（root 直接跑 pm），支持 split apk。

    ``timeout`` 是**每条** push/pm 命令的超时；默认 None = 按 apk 总体积自动估算
    （固定预算 + 体积 / 保守吞吐，见 ``_transfer_timeout``）——机队的 split 包
    1~2GB，正常推送就要几分钟到几十分钟，固定 120s 会把正常传输当卡死杀掉。
    显式传值则原样使用（仍会对大分片推送取体积估值作为下界）。

    ``pkg_path`` 可以是单个 apk、apk 列表，或含 ``*.apk`` 的目录。多个文件用
    install-create/write/commit 一次装齐（base + split_config.* 分开装会失败或装成残缺包）。
    返回 pm/安装器的原始输出（含 ``Success`` 或 ``Failure [...]``）。

    安装期损坏（设备重启/存储抖动打断 pm 的 native lib 解包）会让包"装成功"、但
    ``/data/app/.../lib/<abi>/*.so`` 变成全零（实测过 ``bad ELF magic: 00000000``），直到 app 崩了才暴露。
    ``verify_libs`` 在安装成功后对照 APK 条目校验这些 lib（缺失/0 字节/头 4 字节
    全零/大小不符），命中就重装，最多 ``verify_retries`` 次；仍坏则返回
    ``Failure [native lib corrupt after N installs: ...]``。
    APK 是 ``extractNativeLibs=false`` 直载形态（lib 未压缩 + 4K 对齐）时，安装后
    设备上不会有解包文件，探测到空目录是正常形态：跳过校验并留 info 日志，不重装。

    ``package`` 是 APK 的包名（``install_if_not_exist`` 直接传）；不传时用安装前后
    ``pm list packages -f -3`` 的 codePath 差异推断，推断不出就跳过校验（不误判）。
    """
    apk_files = _apk_file_list(pkg_path)
    for apk in apk_files:
      assert os.path.exists(apk), apk
    names = ', '.join(os.path.basename(apk) for apk in apk_files)
    if timeout is None:
      timeout = self._file_transfer_timeout(apk_files)
      logger.debug('device %s: install %s: auto timeout %ss', self.device_id, names, timeout)
    remote_paths = self._push_apks_for_install(apk_files, timeout)
    if remote_paths is None:
      return f'Failure [push apk failed: {names}]'
    if use_root:
      shell = self.root_shell
    else:
      shell = self.shell

    lib_dir = _APK_ABI_TO_LIB_DIR.get(self.cpu_abi)
    # APK 里的条目是 lib/<abi-v7a 长名>/，装完后解到 lib/<arm64 短名>/——两个名字要分开用
    expected = _apk_native_lib_sizes(apk_files, self.cpu_abi) if (verify_libs and lib_dir) else {}
    before = None
    if expected and package is None:
      before = self._package_paths_snapshot()

    attempts = 0
    res = ''
    while True:
      attempts += 1
      if len(remote_paths) == 1:
        res = shell('pm install -r -t ' + shlex.quote(remote_paths[0]), timeout=timeout)
      else:
        res = self._install_split_apks(shell, apk_files, remote_paths, timeout)
      if 'Success' not in res or not expected:
        break
      target = package or (self._installed_package_by_diff(before) if before else None)
      if target is None:
        logger.debug('device %s: install %s: cannot resolve package for lib verify; skip',
          self.device_id, names)
        break
      report = self._installed_lib_report(target, lib_dir, shell)
      if report is None:
        # 探测不可信（超时/su 拒绝/输出截断）或没有 lib 目录。这里不判失败是刻意的，
        # 但必须留一条默认可见的痕迹：否则一个真的全零 .so 会静默通过安装校验。
        logger.info('device %s: install %s: skip native lib verify for %s: probe report '
          'unavailable (zeroed-lib check not performed)', self.device_id, names, target)
        break
      if not report and _apk_native_libs_loaded_directly(apk_files, self.cpu_abi):
        # extractNativeLibs=false 的包（机队 baidu.input 定制包）：设备上
        # lib/<abi>/ 目录存在但为空（或不存在），lib 直接从 APK mmap。空报告是
        # 正常形态，判"全部 missing"会误杀正常安装并白重装 3 次。
        logger.info('device %s: install %s: libs loaded from APK (extractNativeLibs=false), '
          'verify skipped for %s', self.device_id, names, target)
        break
      bad = _corrupt_native_libs(expected, report)
      if not bad:
        break
      detail = ', '.join(f'{name}({why})' for name, why in bad[:6])
      logger.warning('device %s: install %s: native lib corrupt after attempt %d: %s',
        self.device_id, target, attempts, detail)
      if attempts > verify_retries:
        res = f'Failure [native lib corrupt after {attempts} installs: {detail}]'
        break

    if clear_cache:
      shell('rm -f ' + ' '.join(shlex.quote(path) for path in remote_paths), timeout=timeout)
    # Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE: Scanning Failed.: Package xxxx could not be assigned a valid UID]
    if 'INSTALL_FAILED_INSUFFICIENT_STORAGE' in res and 'valid UID' in res:
      self.reboot(f'install {names} fail:{res}')
    return res

  @cached_property
  def storage_info(self):
    rom_size = self.get_rom_size()
    return f'{self.get_ram_size()}+{rom_size["available_rom"]}/{rom_size["total_rom"]}'

  def get_processes_by_uid(self, target_uid: int, save_name=False):
    output = self.shell("ps -A -o USER,UID,PID,NAME")
    if not output:
      return []
    processes = []
    uid_str = str(target_uid)
    for line in output.splitlines():
      if not line.strip():
        continue
      match = re.match(r'^\s*(\S+)\s+(\d+)\s+(\d+)\s+(\S+)\s*$', line)
      if match:
        user, uid, pid, name = match.groups()
        if uid == uid_str:
          if save_name:
            processes.append({'pid': int(pid), 'name': name})
          else:
            processes.append(pid)
    return processes

  def list_opened_files_by_pid(self, pid):
    """通过 PID 获取所有打开的文件路径"""

    # 列出 fd 目录下所有文件描述符
    fd_list = self.root_shell(f"ls /proc/{pid}/fd/").split()
    if not fd_list:
      logger.info("无法读取 fd 目录（可能权限不足）")
      return []

    opened_files = []
    invalid_prefixes = ("pipe:", "/dev", "/proc", "anon_inode:")  # "socket:",

    for fd in fd_list:
      # 读取软链接真实路径
      path = self.root_shell(f"readlink /proc/{pid}/fd/{fd}")
      if not path:
        continue

      # 过滤无效路径
      if path.startswith(invalid_prefixes):
        continue
      if path in opened_files:
        continue

      opened_files.append(path)

    return opened_files

  def watch_plugin(_self, target_pkg: str, plugin: Plugin, change_restart=False, attach=False):
    from watchdog.events import FileSystemEventHandler
    target_uid = _self.get_package_uid(target_pkg)
    _self.reload_plugin(plugin)

    plugin_dex = plugin.plugin_dex
    if not attach:
      _self.add_plugin_rule(plugin, target_pkg)

    class FileChangeHandler(FileSystemEventHandler):

      def __init__(self):
        self.debounce_delay = 0.5  # 防抖延迟（秒）
        self.plugin_md5 = file_md5(plugin_dex)
        self.last_processed = 0

      def handle_plugin_change(self):
        try:
          new_md5 = file_md5(plugin_dex)
          if new_md5 == self.plugin_md5:
            return
          current_time = time.time()
          # 防抖处理
          if current_time - self.last_processed < self.debounce_delay:
            return
          self.last_processed = current_time
          self.plugin_md5 = new_md5
          # unload_plugin_dex 是整包卸载：同一 dex 还有别的插件 entry 时，watch
          # 的单插件热重载会漏掉兄弟插件（Java 注解钩子被整包卸掉、只剩本 entry
          # 被重加）。这种形态要求调用方用 attach_with_plugin_ids 传整包。
          shared = [p for p in Plugin.plugin_tables.values()
                    if p is not plugin and _plugin_dex_key(p) == _plugin_dex_key(plugin)]
          if shared:
            logger.error(
              f"插件 dex {_plugin_dex_key(plugin)} 被 {len(shared) + 1} 个插件 entry 共享；"
              "watch 的单插件热重载无法安全处理整包，请改用 attach_with_plugin_ids 或重启")
            return
          _self._push_plugin_asset(plugin_dex, plugin.dex_device_dst, mode='444', check=True)
          if change_restart:
            _self.stop_app(target_pkg)
            _self.start_app(target_pkg)
            if attach:
              time.sleep(10)
              pids = _self.client.get_java_processes_by_uid(target_uid)
              _self.attach_with_plugin_ids(pids, [plugin])
          else:
            pids = _self.client.get_java_processes_by_uid(target_uid)
            if not pids:
              _self.start_app(target_pkg)
              time.sleep(10)
              pids = _self.client.get_java_processes_by_uid(target_uid)
              for pid in pids:
                _self.client.load_plugin_by_id(pid, plugin.plugin_id)
            else:
              for pid in pids:
                _self.client.unload_plugin_dex(pid, plugin.plugin_id)
                _self.client.load_plugin_by_id(pid, plugin.plugin_id)

        except Exception as e:
          logger.error(f"\n更新插件失败: {str(e)}")

      def on_modified(self, event):
        """处理文件修改事件"""
        if not event.is_directory and event.src_path == os.path.abspath(plugin_dex):
          self.handle_plugin_change()

      def on_created(self, event):
        """处理文件创建事件（针对文件被删除后重新创建的情况）"""
        if not event.is_directory and event.src_path == os.path.abspath(plugin_dex):
          logger.info("检测到版本文件重新创建")
          self.handle_plugin_change()

    event_handler = FileChangeHandler()
    from watchdog.observers import Observer
    observer = Observer()
    observer.schedule(event_handler, plugin_dex, recursive=False)
    observer.start()
    logger.info(f"开始监控插件: {Observer} ")
    logger.info("按Ctrl+C停止监控")
    try:
      while True:
        time.sleep(5)
    except KeyboardInterrupt:
      observer.stop()
      logger.info("\n监控已停止")
    observer.join()


class DeviceManager:

  def __init__(self):
    self.devices = {}
    self._lock = threading.RLock()
    self._endpoint_locks = {}
    self._health = {}
    self._closed = False
    self._metrics = {
      'health_checks': 0,
      'health_cache_hits': 0,
      'health_failures': 0,
      'health_invalidations': 0,
      'device_creations': 0,
    }

  @contextmanager
  def endpoint_lock(self, device_id):
    with self._lock:
      entry = self._endpoint_locks.get(device_id)
      if entry is None:
        entry = {'lock': threading.Lock(), 'users': 0}
        self._endpoint_locks[device_id] = entry
      entry['users'] += 1
      lock = entry['lock']
    try:
      with lock:
        yield
    finally:
      with self._lock:
        entry['users'] -= 1
        if entry['users'] == 0 and self._endpoint_locks.get(device_id) is entry:
          self._endpoint_locks.pop(device_id, None)

  def _record_health(self, device_id, alive, result=None, reason='probe'):
    now = time.monotonic()
    with self._lock:
      self._metrics['health_checks'] += 1
      if not alive:
        self._metrics['health_failures'] += 1
      self._health[device_id] = {
        'alive': bool(alive),
        'checked_at': now,
        'expires_at': now + AdbConfig.device_health_ttl,
        'error_code': result.error_code if result is not None else (
          AdbErrorCode.OK if alive else AdbErrorCode.COMMAND_FAILED),
        'return_code': result.return_code if result is not None else None,
        'elapsed_ms': result.elapsed_ms if result is not None else None,
        'reason': reason,
        'server_port': adb_server_port_for(device_id),
      }

  def invalidate_health(self, device_id, reason='device_event'):
    now = time.monotonic()
    with self._lock:
      self._metrics['health_invalidations'] += 1
      previous = self._health.get(device_id, {})
      self._health[device_id] = {
        'alive': False,
        'checked_at': now,
        'expires_at': now,
        'error_code': AdbErrorCode.COMMAND_FAILED,
        'return_code': previous.get('return_code'),
        'elapsed_ms': previous.get('elapsed_ms'),
        'reason': reason,
        'server_port': adb_server_port_for(device_id),
      }

  def _cached_health(self, device_id, now):
    with self._lock:
      device = self.devices.get(device_id)
      health = self._health.get(device_id)
      if health and health['expires_at'] > now:
        self._metrics['health_cache_hits'] += 1
        return health, device
      return None, device

  def health_snapshot(self):
    now = time.monotonic()
    with self._lock:
      devices = {
        device_id: {
          'alive': health['alive'],
          'age_seconds': max(0, now - health['checked_at']),
          'ttl_remaining': max(0, health['expires_at'] - now),
          'error_code': health['error_code'],
          'return_code': health['return_code'],
          'elapsed_ms': health['elapsed_ms'],
          'reason': health.get('reason'),
          'server_port': health.get('server_port', adb_server_port_for(device_id)),
        }
        for device_id, health in self._health.items()
      }
      servers = {}
      for port in AdbConfig.adb_server_ports:
        shard_devices = [health for health in devices.values() if health['server_port'] == port]
        servers[port] = {
          'device_count': len(shard_devices),
          'alive_count': sum(1 for health in shard_devices if health['alive']),
          'health_failures': sum(
            1 for health in shard_devices if not health['alive']
          ),
        }
      return {'metrics': dict(self._metrics), 'devices': devices, 'servers': servers}

  def get_cached_device(self, device_id):
    with self._lock:
      return self.devices.get(device_id)

  def pop_cached_device(self, device_id, clear_health=True):
    with self._lock:
      if clear_health:
        self._health.pop(device_id, None)
      return self.devices.pop(device_id, None)

  def remove_device(self, device_id):
    with self.endpoint_lock(device_id):
      device: AlbatrossDevice = self.pop_cached_device(device_id)
      if device is not None:
        device.close()
      return device

  def _evict_offline_device(self, device_id, probe_id):
    stale = self.pop_cached_device(device_id, clear_health=False)
    if AdbConfig.adb_transport_owner and parse_tcp_endpoint(probe_id) is not None:
      coordinator = AdbConfig.connection_coordinator
      if coordinator.disconnect_cleanup_due(probe_id, time.monotonic()):
        disconnected = _clear_cached_transport(probe_id, stale)
        if disconnected:
          coordinator.record_failure(
            probe_id, time.monotonic(), AdbErrorCode.COMMAND_FAILED,
          )
        else:
          _record_disconnect_outcome(probe_id, False)
        return
    if stale is not None:
      try:
        stale.prevent_new_forwards()
        ports = stale.close_rpc_clients()
        stale.cleanup_forwards(ports, timeout=2)
      except Exception:
        logger.exception('failed to clean offline device %s', device_id)

  def _get_device_singleflight(self, device_id, validate_transport):
    with self._lock:
      if self._closed:
        raise RuntimeError('device manager is closed')
    health, cached = self._cached_health(device_id, time.monotonic())
    if health is not None:
      if health['alive'] and cached is not None:
        return cached
      if not health['alive']:
        raise DeviceOffline(device_id)
    probe_id = device_id
    if cached is not None and not cached.usb_mode:
      probe_id = cached.get_connect_device_id()
    if validate_transport:
      list_result, devices = list_devices(
        server_port=adb_server_port_for(probe_id),
      )
      if not list_result.ok:
        logger.warning(
          'adb devices failed error=%s code=%s elapsed_ms=%.1f',
          list_result.error_code, list_result.return_code, list_result.elapsed_ms,
        )
        raise NoDeviceFound()
      if not devices:
        self._record_health(device_id, False, reason='adb_devices_missing')
        self._evict_offline_device(device_id, probe_id)
        raise NoDeviceFound()
      if device_id not in devices:
        self._record_health(device_id, False, reason='adb_devices_missing')
        self._evict_offline_device(device_id, probe_id)
        raise DeviceNoFindErr(device_id)
    with self._lock:
      cached = self.devices.get(device_id)
    alive, result = probe_device_alive(probe_id, 2 if cached is None or cached.usb_mode else 3)
    self._record_health(device_id, alive, result)
    with self._lock:
      if self._closed:
        raise RuntimeError('device manager is closed')
    if not alive:
      self._evict_offline_device(device_id, probe_id)
      raise DeviceOffline(device_id)
    if cached is not None:
      return cached
    device = AlbatrossDevice(device_id)
    with self._lock:
      if self._closed:
        should_close = True
      else:
        should_close = False
        self.devices[device_id] = device
        self._metrics['device_creations'] += 1
    if should_close:
      try:
        device.close_rpc_clients()
      except Exception:
        pass
      raise RuntimeError('device manager is closed')
    return device

  def get_devices(self, device_id) -> AlbatrossDevice:
    if device_id:
      with self.endpoint_lock(device_id):
        return self._get_device_singleflight(device_id, AdbConfig.adb_connect_enabled)

    list_result, devices = list_devices()
    if not list_result.ok:
      logger.warning(
        'adb devices failed error=%s code=%s elapsed_ms=%.1f',
        list_result.error_code, list_result.return_code, list_result.elapsed_ms,
      )
      raise NoDeviceFound()
    if not devices:
      raise NoDeviceFound()
    device_id = devices[0]
    if len(devices) > 1:
      logger.info("more than one device,default choose device " + device_id)
    with self.endpoint_lock(device_id):
      return self._get_device_singleflight(device_id, False)

  def close_all(self):
    with self._lock:
      self._closed = True
      devices = list(self.devices.values())
      self.devices.clear()
      self._health.clear()
    for device in devices:
      try:
        device.close()
      except Exception:
        logger.exception('failed to close cached device %s', device.device_id)


_device_manager: DeviceManager | None = None
_device_manager_lock = threading.RLock()


def get_device_manager() -> "DeviceManager":
  global _device_manager
  with _device_manager_lock:
    if _device_manager is None:
      _device_manager = DeviceManager()
    return _device_manager


def get_device_health():
  manager = _device_manager
  if manager is None:
    return {
      'metrics': {},
      'devices': {},
      'servers': {
        port: {'device_count': 0, 'alive_count': 0, 'health_failures': 0}
        for port in AdbConfig.adb_server_ports
      },
    }
  return manager.health_snapshot()


def destroy_device():
  global _device_manager
  with _device_manager_lock:
    manager = _device_manager
    _device_manager = None
  if manager is not None:
    manager.close_all()
